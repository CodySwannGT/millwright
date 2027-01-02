//! The engine's state store in Rust: the same `state.db` file, schema and bytes as `engine/core.py`.
//!
//! A `Store` is one request's transaction, as Python's `Context`: an owner-only home, a supported
//! schema version, the shared writer fence, and either a write transaction (`BEGIN IMMEDIATE`) or a
//! read-only snapshot. Everything written goes through `mw_core::canonical` and the event chain.

use mw_core::{canonical, digest};
use rusqlite::{Connection, OptionalExtension, params, types::ValueRef};
use serde_json::{Map, Value, json};
use std::fs::{self, File};
use std::os::unix::fs::OpenOptionsExt;
use std::os::unix::fs::{FileTypeExt, MetadataExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// An engine error: the same `reason` codes and messages Python returns.
#[derive(Debug, Clone)]
pub struct Error {
    pub code: String,
    pub message: String,
    /// A Python exception other than `core.Error` (KeyError, TypeError, OSError...): the controller
    /// reports it with its type name and no instance, as `controller.py`'s outer handler does.
    pub exception: Option<String>,
    /// `core.Error.next`: what to do instead, where that is known.
    /// Boxed, as `checkpoint` is.
    pub next: Option<Box<str>>,
    /// The `checkpoint` attribute Python attaches to a `stacked` error: the draft, saved before
    /// the ticket moved onto another one.
    /// Boxed, so that every `Result` carrying an error stays small.
    pub checkpoint: Option<Box<str>>,
    /// Where in the engine the error was made, as the last engine frame of a Python traceback.
    /// `faults.note` keeps it; it is no part of what an error is, so equality ignores it.
    pub at: Option<&'static std::panic::Location<'static>>,
}

impl PartialEq for Error {
    fn eq(&self, other: &Self) -> bool {
        self.code == other.code
            && self.message == other.message
            && self.exception == other.exception
            && self.next == other.next
            && self.checkpoint == other.checkpoint
    }
}

impl Eq for Error {}

impl Error {
    /// `core.Error(code, message)`. An empty message reads as the code, as in Python.
    #[track_caller]
    pub fn new(code: &str, message: impl Into<String>) -> Self {
        Error {
            code: code.to_string(),
            message: message.into(),
            exception: None,
            next: None,
            checkpoint: None,
            at: Some(std::panic::Location::caller()),
        }
    }

    /// `core.Error(code, message, next=...)`.
    pub fn with_next(mut self, next: impl Into<String>) -> Self {
        self.next = Some(next.into().into_boxed_str());
        self
    }

    /// A Python built-in exception, by type name: `Error::raised("KeyError")`.
    #[track_caller]
    pub fn raised(name: &str) -> Self {
        let code = if matches!(name, "ValueError" | "KeyError" | "TypeError")
            || name.ends_with("DecodeError")
        {
            "invalid_input"
        } else {
            "operation_failed"
        };
        Error {
            code: code.to_string(),
            message: name.to_string(),
            exception: Some(name.to_string()),
            next: None,
            checkpoint: None,
            at: Some(std::panic::Location::caller()),
        }
    }

    /// The message Python's `str(e)` gives.
    pub fn text(&self) -> &str {
        if self.message.is_empty() {
            &self.code
        } else {
            &self.message
        }
    }
}

/// The error code that tells the caller to undo everything and let Python serve the request: Rust
/// met stored data it cannot represent byte for byte (such as an integer beyond 64 bits).
pub const FALLBACK: &str = "__python_fallback__";

/// Parse stored canonical JSON, refusing anything that would not serialize back to the same bytes.
pub fn stored(text: &str) -> Result<Value, Error> {
    let fallback = || Error::new(FALLBACK, "stored value outside Rust's exact range");
    let value: Value = serde_json::from_str(text).map_err(|_| fallback())?;
    match canonical(&value) {
        Ok(again) if again == text => Ok(value),
        _ => Err(fallback()),
    }
}

/// Returned when Rust must not serve this request, before any effect: the caller runs Python instead.
#[derive(Debug)]
pub enum Open {
    Ready(Box<Store>),
    Failed(Error),
    Python(&'static str),
}

#[track_caller]
pub fn require(condition: bool, code: &str, message: &str) -> Result<(), Error> {
    if condition {
        Ok(())
    } else {
        Err(Error::new(code, message))
    }
}

fn sql(e: rusqlite::Error) -> Error {
    Error::new("storage", e.to_string())
}

/// `core.now`: whole seconds. Shadow builds (feature `shadow`, never shipped) read
/// MW_SHADOW_CLOCK so comparisons with Python are reproducible.
pub fn now() -> i64 {
    #[cfg(feature = "shadow")]
    if let Some(clock) = std::env::var("MW_SHADOW_CLOCK")
        .ok()
        .and_then(|v| v.parse().ok())
    {
        return clock;
    }
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

/// The comparison clock of shadow builds (MW_SHADOW_CLOCK); `None` in shipped builds. Helpers use
/// it where `engine-rs/shadow/python_entry.py` pins another clock for Python, such as Git commit
/// dates, so both twins write the same bytes.
pub fn shadow_clock() -> Option<i64> {
    #[cfg(feature = "shadow")]
    if let Some(clock) = std::env::var("MW_SHADOW_CLOCK")
        .ok()
        .and_then(|v| v.parse().ok())
    {
        return Some(clock);
    }
    None
}

/// `time.process_time()`: this process's CPU seconds. Shadow builds with MW_SHADOW_CLOCK read 0.0,
/// as `engine-rs/shadow/python_entry.py` makes Python's, since CPU time is never reproducible.
pub fn process_time() -> f64 {
    #[cfg(feature = "shadow")]
    if std::env::var_os("MW_SHADOW_CLOCK").is_some() {
        return 0.0;
    }
    let mut t = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // SAFETY: clock_gettime writes one timespec into `t`.
    #[allow(unsafe_code)]
    let ok = unsafe { libc::clock_gettime(libc::CLOCK_PROCESS_CPUTIME_ID, &mut t) } == 0;
    if ok {
        t.tv_sec as f64 + t.tv_nsec as f64 * 1e-9
    } else {
        0.0
    }
}

/// `time.monotonic_ns()`: the clock Python reads (mach_absolute_time on macOS). Shadow builds with
/// MW_SHADOW_CLOCK read that second in nanoseconds, as `engine-rs/shadow/python_entry.py` makes
/// Python's, since the monotonic clock is never reproducible.
pub fn monotonic_ns() -> i64 {
    #[cfg(feature = "shadow")]
    if let Some(clock) = shadow_clock() {
        return clock * 1_000_000_000;
    }
    #[cfg(target_os = "macos")]
    let clock = libc::CLOCK_UPTIME_RAW;
    #[cfg(not(target_os = "macos"))]
    let clock = libc::CLOCK_MONOTONIC;
    let mut ts = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // SAFETY: clock_gettime writes one timespec we own.
    #[allow(unsafe_code)]
    unsafe {
        libc::clock_gettime(clock, &mut ts);
    }
    ts.tv_sec * 1_000_000_000 + ts.tv_nsec
}

/// A process ID that no process has, for shadow builds (beyond any macOS or Linux PID).
pub const SHADOW_PID: u32 = 4_194_302;

/// `os.getpid()` where work records a lease's driver. Shadow builds with MW_SHADOW_CLOCK read
/// SHADOW_PID, as `engine-rs/shadow/python_entry.py` makes `work`'s, since the twins run in
/// different processes; a later request sees that driver gone, as it would be.
pub fn driver_pid() -> u32 {
    #[cfg(feature = "shadow")]
    if shadow_clock().is_some() {
        return SHADOW_PID;
    }
    std::process::id()
}

static TEST_IDS: AtomicU64 = AtomicU64::new(0);

/// Restart shadow IDs, as each Python request process does.
pub fn reset_test_ids() {
    TEST_IDS.store(0, Ordering::SeqCst);
}

/// `core.uid`: `secrets.token_hex(16)`. Shadow builds read MW_SHADOW_SEED and produce the same
/// sequence as `engine-rs/shadow/python_entry.py`.
pub fn uid() -> String {
    #[cfg(feature = "shadow")]
    if let Ok(seed) = std::env::var("MW_SHADOW_SEED") {
        let n = TEST_IDS.fetch_add(1, Ordering::SeqCst) + 1;
        let mut h = mw_core::sha256_hex(format!("{seed}/{n}").as_bytes());
        h.truncate(32);
        return h;
    }
    random_hex()
}

/// `secrets.token_hex(32)` for a key that `engine-rs/shadow/python_entry.py` pins to two seeded
/// IDs in Python (`outside` keys): shadow builds with MW_SHADOW_SEED do the same, so both twins
/// hold the same key. Every other build reads the OS random source.
pub fn key_hex32() -> Result<String, Error> {
    #[cfg(feature = "shadow")]
    if std::env::var_os("MW_SHADOW_SEED").is_some() {
        return Ok(format!("{}{}", uid(), uid()));
    }
    let mut bytes = [0u8; 32];
    File::open("/dev/urandom")
        .and_then(|mut f| {
            use std::io::Read;
            f.read_exact(&mut bytes)
        })
        .map_err(|_| Error::raised("OSError"))?;
    Ok(bytes.iter().map(|b| format!("{b:02x}")).collect())
}

/// 16 random bytes as hex. Unlike `uid`, never part of the shadow ID sequence: Python names
/// staged files with `tempfile`, which does not draw from `core.uid`.
fn random_hex() -> String {
    let mut bytes = [0u8; 16];
    if let Ok(mut f) = File::open("/dev/urandom") {
        use std::io::Read;
        let _ = f.read_exact(&mut bytes);
    }
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// `core.safe`: a request or record ID that is safe in paths and keys.
pub fn safe(s: &str) -> Result<(), Error> {
    let ok = !s.is_empty()
        && s.len() <= 100
        && s.as_bytes()[0].is_ascii_alphanumeric()
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'.' || b == b'-')
        && !s.contains("..");
    require(ok, "invalid_id", "")
}

/// `os.getuid()`.
pub fn current_uid() -> u32 {
    // SAFETY: getuid has no preconditions and cannot fail.
    #[allow(unsafe_code)]
    unsafe {
        libc::getuid()
    }
}

#[derive(Debug)]
pub struct Store {
    pub home: PathBuf,
    /// The installed package (Python's `c.root`).
    pub root: PathBuf,
    pub request: String,
    pub actor: String,
    pub role: String,
    pub instance: String,
    pub snapshot: bool,
    /// Scheduler hints, as Python's `c.poll`, `c.recheck` and `c.observe_storage`.
    pub poll: Option<Value>,
    pub recheck: i64,
    pub observe_storage: bool,
    /// `Context.admitted`: the candidate whose turn to be checked it is, and where. Ends with the
    /// transaction.
    pub admitted: Option<Value>,
    /// Whether this request has committed a write transaction: after that, handing it to Python
    /// would do its effects twice.
    pub committed: std::sync::atomic::AtomicBool,
    /// Attributes Python handlers set on the Context for the rest of the request
    /// (`c.qualifying_ticket = ...`, read back with `getattr(c, name, None)`).
    pub attrs: serde_json::Map<String, Value>,
    db: Connection,
    _writer_lock: Option<File>,
    /// The path the writer fence was opened from (Python's `c._writer_lock.name`).
    writer_path: Option<PathBuf>,
}

impl Store {
    /// `Context(home, request, init=False, snapshot=...)` for an existing home. Setup, legacy homes
    /// without a writer fence and schema creation stay in Python.
    pub fn open(home: &Path, root: &Path, request: &str, snapshot: bool) -> Open {
        let meta = match fs::metadata(home) {
            Ok(m) => m,
            Err(_) => {
                return Open::Failed(Error::new(
                    "private_home",
                    "Run setup with an owner-only MW_HOME",
                ));
            }
        };
        if !(meta.is_dir() && meta.uid() == current_uid() && meta.mode() & 0o077 == 0) {
            return Open::Failed(Error::new(
                "private_home",
                "Run setup with an owner-only MW_HOME",
            ));
        }
        let path = home.join("state.db");
        if !path.exists() {
            return Open::Failed(Error::new("setup_required", ""));
        }
        // The fence file is created only by Python's first write; leave that to Python.
        if !home.join("writer.json").exists() {
            return Open::Python("no writer fence yet");
        }
        let db = match Connection::open(&path) {
            Ok(db) => db,
            Err(e) => return Open::Failed(sql(e)),
        };
        let _ = db.busy_timeout(Duration::from_secs(45));
        let mut store = Store {
            home: home.to_path_buf(),
            root: root.to_path_buf(),
            request: request.to_string(),
            poll: None,
            recheck: 0,
            observe_storage: false,
            admitted: None,
            committed: std::sync::atomic::AtomicBool::new(false),
            attrs: serde_json::Map::new(),
            actor: "owner".into(),
            role: "owner".into(),
            instance: String::new(),
            snapshot: false,
            db,
            _writer_lock: None,
            writer_path: None,
        };
        match store.begin(snapshot) {
            Ok(None) => Open::Ready(Box::new(store)),
            Ok(Some(reason)) => Open::Python(reason),
            Err(e) => Open::Failed(e),
        }
    }

    fn begin(&mut self, snapshot: bool) -> Result<Option<&'static str>, Error> {
        let version: i64 = self
            .db
            .query_row("pragma user_version", [], |r| r.get(0))
            .map_err(sql)?;
        require((0..=5).contains(&version), "schema", "")?;
        // Reader 5 marks a home with delivery lanes (engine/lanes.py, lane_policy.py): still Python's.
        if version == 5 {
            return Ok(Some("reader 5 delivery lanes"));
        }
        self.snapshot = snapshot && self.get("writer", "primary")?.is_some();
        if self.snapshot {
            self.db.execute_batch("PRAGMA query_only=ON").map_err(sql)?;
            self.fence()?;
            self.db.execute_batch("BEGIN").map_err(sql)?;
            require(self.all("retirement")?.is_empty(), "WRITER_FENCED", "")?;
            require(
                self.get("writer", "primary")?.is_some(),
                "WRITER_AUTHORITY_OFFLINE",
                "",
            )?;
        } else {
            self.db.execute_batch("BEGIN IMMEDIATE").map_err(sql)?;
        }
        let Some(system) = self.get("system", "instance")? else {
            return Ok(Some("setup required"));
        };
        self.instance = system["uuid"].as_str().unwrap_or_default().to_string();
        self.fence()?;
        // Python enrolls the primary writer record on a home's first write; leave that to Python.
        if !self.snapshot && self.get("writer", "primary")?.is_none() {
            return Ok(Some("writer record not yet enrolled"));
        }
        Ok(None)
    }

    /// `ops_writer.fence` for a home whose fence already exists: hold the shared lock for the request.
    fn fence(&mut self) -> Result<(), Error> {
        if self._writer_lock.is_some() {
            return Ok(());
        }
        require(self.all("retirement")?.is_empty(), "WRITER_FENCED", "")?;
        let meta = self.home.join("writer.json");
        let record: Value = serde_json::from_str(&private(&meta)?)
            .map_err(|_| Error::new("UNSAFE_CREDENTIAL", ""))?;
        let path = PathBuf::from(record["path"].as_str().unwrap_or_default());
        require(path.exists(), "WRITER_AUTHORITY_OFFLINE", "")?;
        let file = File::open(&path).map_err(|_| Error::new("WRITER_AUTHORITY_OFFLINE", ""))?;
        file.lock_shared()
            .map_err(|_| Error::new("WRITER_FENCED", ""))?;
        let mut held = String::new();
        {
            use std::io::Read;
            (&file)
                .read_to_string(&mut held)
                .map_err(|_| Error::new("WRITER_FENCED", ""))?;
        }
        // Python's digest of a string hashes its canonical JSON form, quotes included.
        let token = Value::String(record["token"].as_str().unwrap_or_default().to_string());
        let want = digest(&token).map_err(|_| Error::new("WRITER_FENCED", ""))?;
        require(held == want, "WRITER_FENCED", "")?;
        self._writer_lock = Some(file);
        self.writer_path = Some(path);
        Ok(())
    }

    /// `c._writer_lock`: the shared writer fence this request holds, if any.
    pub fn writer_lock(&self) -> Option<&File> {
        self._writer_lock.as_ref()
    }

    /// `c._writer_lock = open(path)`, for `ops_writer.fence`: the file and the path it was opened from.
    pub fn hold_writer_lock(&mut self, file: File, path: PathBuf) {
        self._writer_lock = Some(file);
        self.writer_path = Some(path);
    }

    /// `c._writer_lock = None`: give up the held fence (closing it releases the lock).
    pub fn take_writer_lock(&mut self) -> Option<File> {
        self.writer_path = None;
        self._writer_lock.take()
    }

    /// `Path(c._writer_lock.name)`: the shared writer fence this request holds, if any.
    pub fn writer_lock_name(&self) -> Option<&Path> {
        self.writer_path.as_deref()
    }

    pub fn get(&self, kind: &str, id: &str) -> Result<Option<Value>, Error> {
        let row: Option<String> = self
            .db
            .query_row(
                "select data from records where kind=? and id=?",
                params![kind, id],
                |r| r.get(0),
            )
            .optional()
            .map_err(sql)?;
        row.map(|s| stored(&s)).transpose()
    }

    pub fn need(&self, kind: &str, id: &str) -> Result<Value, Error> {
        self.get(kind, id)?
            .ok_or_else(|| Error::new("missing", format!("{kind} {id} not found")))
    }

    /// `Context.get(kind, id)` with any JSON `id`, bound as Python's sqlite3 binds it: `None` never
    /// matches, a list or dict raises ProgrammingError, and a number (which SQLite may compare as
    /// text) goes to Python.
    pub fn get_id(&self, kind: &str, id: &Value) -> Result<Option<Value>, Error> {
        match id {
            Value::String(s) => self.get(kind, s),
            Value::Null => Ok(None),
            Value::Array(_) | Value::Object(_) => Err(Error::raised("ProgrammingError")),
            _ => Err(Error::new(FALLBACK, "numeric record id")),
        }
    }

    /// `Context.need(kind, id)` with any JSON `id` (see `get_id`).
    pub fn need_id(&self, kind: &str, id: &Value) -> Result<Value, Error> {
        let shown = match id {
            Value::String(s) => s.clone(),
            Value::Null => "None".into(),
            other => other.to_string(),
        };
        self.get_id(kind, id)?
            .ok_or_else(|| Error::new("missing", format!("{kind} {shown} not found")))
    }

    pub fn all(&self, kind: &str) -> Result<Vec<Value>, Error> {
        let mut stmt = self
            .db
            .prepare("select data from records where kind=? order by rowid")
            .map_err(sql)?;
        let rows = stmt
            .query_map(params![kind], |r| r.get::<_, String>(0))
            .map_err(sql)?;
        rows.map(|r| stored(&r.map_err(sql)?)).collect()
    }

    /// The raw connection, for handlers that query the tables directly as Python's `c.db` does.
    pub fn db(&self) -> &Connection {
        &self.db
    }

    /// `Context.wake_by`: time-sensitive work bounds how long an idle observation can be reused.
    pub fn wake_by(&mut self, deadline: i64) {
        self.recheck = self.recheck.min(deadline);
    }

    /// `Context.lock`: start a write transaction again after `unlock`.
    pub fn lock(&mut self) -> Result<(), Error> {
        if !self.in_transaction() {
            self.db.execute_batch("BEGIN IMMEDIATE").map_err(sql)?;
            self.admitted = None;
            self.fence()?;
        }
        Ok(())
    }

    /// `Context.unlock`: commit what this request has written so far.
    pub fn unlock(&self) -> Result<(), Error> {
        if self.in_transaction() {
            self.db.execute_batch("COMMIT").map_err(sql)?;
            self.committed
                .store(true, std::sync::atomic::Ordering::SeqCst);
        }
        Ok(())
    }

    /// `Context.commit`: make the writes so far durable and continue in a new write transaction.
    pub fn checkpoint(&mut self) -> Result<(), Error> {
        self.unlock()?;
        self.lock()
    }

    /// `Context.delete`.
    pub fn delete(&self, kind: &str, id: &str) -> Result<(), Error> {
        require(self.in_transaction(), "unlocked", "")?;
        self.db
            .execute(
                "delete from records where kind=? and id=?",
                params![kind, id],
            )
            .map_err(sql)?;
        self.event(kind, id, &json!({"deleted": true}))
    }

    /// `Context.blob`: store bytes under their digest and read them back.
    pub fn blob(&self, data: &[u8]) -> Result<String, Error> {
        let h = mw_core::sha256_hex(data);
        let path = self.home.join("artifacts").join(&h);
        if !path.exists() {
            write_private(&path, data, false)?;
        }
        self.read_artifact(&h)?;
        Ok(h)
    }

    pub fn in_transaction(&self) -> bool {
        !self.db.is_autocommit()
    }

    /// `Context.put`: bump the revision, stamp the time and append the event, in this transaction.
    pub fn put(
        &self,
        kind: &str,
        id: &str,
        data: &Map<String, Value>,
        expected: Option<i64>,
    ) -> Result<Value, Error> {
        require(self.in_transaction(), "unlocked", "")?;
        let rev = self
            .get(kind, id)?
            .and_then(|v| v["rev"].as_i64())
            .unwrap_or(0);
        require(
            expected.is_none_or(|e| e == rev),
            "stale_revision",
            &format!("{kind} {id} at {rev}"),
        )?;
        let mut obj = data.clone();
        obj.insert("id".into(), json!(id));
        obj.insert("rev".into(), json!(rev + 1));
        obj.insert("updated".into(), json!(now()));
        let obj = Value::Object(obj);
        let text = canonical(&obj).map_err(|_| Error::new("storage", "uncanonical value"))?;
        self.db
            .execute(
                "insert or replace into records values(?,?,?)",
                params![kind, id, text],
            )
            .map_err(sql)?;
        self.event(kind, id, &obj)?;
        Ok(obj)
    }

    /// `Context.event`: append one row to the hash chain.
    pub fn event(&self, kind: &str, id: &str, data: &Value) -> Result<(), Error> {
        require(self.in_transaction(), "unlocked", "")?;
        let prev: Option<String> = self
            .db
            .query_row(
                "select hash from events order by seq desc limit 1",
                [],
                |r| r.get(0),
            )
            .optional()
            .map_err(sql)?;
        let body =
            json!({"schema": 1, "request": self.request, "instance": self.instance, "body": data});
        let body = canonical(&body).map_err(|_| Error::new("storage", "uncanonical value"))?;
        let at = now();
        let prev = prev.unwrap_or_default();
        let row = json!([kind, id, self.actor, at, body, prev]);
        let hash = digest(&row).map_err(|_| Error::new("storage", "uncanonical value"))?;
        self.db
            .execute(
                "insert into events(kind,id,actor,at,data,prev,hash) values(?,?,?,?,?,?,?)",
                params![kind, id, self.actor, at, body, prev, hash],
            )
            .map_err(sql)?;
        Ok(())
    }

    /// Every event row in order, as JSON values of its stored columns (for `audit.verify`).
    pub fn events(&self) -> Result<Vec<(Vec<Value>, String)>, Error> {
        let mut stmt = self
            .db
            .prepare("select kind,id,actor,at,data,prev,hash from events order by seq")
            .map_err(sql)?;
        let rows = stmt
            .query_map([], |r| {
                let mut cols = Vec::with_capacity(6);
                for i in 0..6 {
                    cols.push(column(r.get_ref(i)?));
                }
                let hash = match r.get_ref(6)? {
                    ValueRef::Text(t) => String::from_utf8_lossy(t).into_owned(),
                    _ => String::new(),
                };
                Ok((cols, hash))
            })
            .map_err(sql)?;
        rows.map(|r| r.map_err(sql)).collect()
    }

    pub fn request_receipt(&self, key: &str) -> Result<Option<(String, Option<String>)>, Error> {
        self.db
            .query_row(
                "select fingerprint, response from requests where id=?",
                params![key],
                |r| Ok((r.get::<_, String>(0)?, r.get::<_, Option<String>>(1)?)),
            )
            .optional()
            .map_err(sql)
    }

    pub fn request_start(&self, key: &str, fingerprint: &str) -> Result<(), Error> {
        self.db
            .execute(
                "insert into requests values(?,?,NULL)",
                params![key, fingerprint],
            )
            .map_err(sql)?;
        Ok(())
    }

    pub fn request_forget(&self, key: &str) -> Result<(), Error> {
        self.db
            .execute("delete from requests where id=?", params![key])
            .map_err(sql)?;
        Ok(())
    }

    pub fn request_finish(&self, key: &str, response: &str) -> Result<(), Error> {
        self.db
            .execute(
                "update requests set response=? where id=?",
                params![response, key],
            )
            .map_err(sql)?;
        Ok(())
    }

    pub fn commit(&self) -> Result<(), Error> {
        self.db.execute_batch("COMMIT").map_err(sql)?;
        self.committed
            .store(true, std::sync::atomic::Ordering::SeqCst);
        Ok(())
    }

    pub fn rollback(&self) {
        if self.in_transaction() {
            let _ = self.db.execute_batch("ROLLBACK");
        }
    }

    /// `Context.read`: a stored blob, checked against its name.
    pub fn read_artifact(&self, hash: &str) -> Result<Vec<u8>, Error> {
        read_artifact(&self.home, hash)
    }

    /// `Context.get(kind, id)` where `id` is a value from stored data: SQLite compares the bound
    /// value with the TEXT column as text, so integers and booleans find the record named by their
    /// digits, `None` finds nothing, and lists or dicts cannot be bound.
    pub fn get_value(&self, kind: &str, id: &Value) -> Result<Option<Value>, Error> {
        match id_text(id)? {
            Some(id) => self.get(kind, &id),
            None => Ok(None),
        }
    }

    /// `Context.need(kind, id)` for a value `id`, with Python's `f"{kind} {id} not found"`.
    pub fn need_value(&self, kind: &str, id: &Value) -> Result<Value, Error> {
        let text = id_text(id)?;
        let found = match &text {
            Some(id) => self.get(kind, id)?,
            None => None,
        };
        found.ok_or_else(|| {
            let shown = match id {
                Value::Null => "None".to_string(),
                Value::Bool(true) => "True".to_string(),
                Value::Bool(false) => "False".to_string(),
                _ => text.unwrap_or_default(),
            };
            Error::new("missing", format!("{kind} {shown} not found"))
        })
    }
}

/// The text SQLite compares with a TEXT column for a bound Python value, `None` for NULL.
pub fn id_text(id: &Value) -> Result<Option<String>, Error> {
    match id {
        Value::String(s) => Ok(Some(s.clone())),
        Value::Null => Ok(None),
        Value::Bool(b) => Ok(Some(if *b { "1" } else { "0" }.to_string())),
        Value::Number(n) => match (n.as_i64(), n.as_u64()) {
            (Some(i), _) => Ok(Some(i.to_string())),
            (None, Some(_)) => Err(Error::raised("OverflowError")),
            // SQLite renders REAL values its own way; leave them to Python.
            _ => Err(Error::new(FALLBACK, "real-valued record key")),
        },
        _ => Err(Error::raised("ProgrammingError")),
    }
}

/// `core.read_artifact(home, h)`: a stored blob under any home, checked against its name.
pub fn read_artifact(home: &Path, hash: &str) -> Result<Vec<u8>, Error> {
    let ok = hash.chars().count() == 64
        && hash
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b));
    require(ok, "digest", "")?;
    let path = home.join("artifacts").join(hash);
    require(path.is_file(), "missing_artifact", "")?;
    let bytes = fs::read(&path).map_err(|_| Error::new("missing_artifact", ""))?;
    require(mw_core::sha256_hex(&bytes) == hash, "artifact_corrupt", "")?;
    Ok(bytes)
}

fn column(v: ValueRef) -> Value {
    match v {
        ValueRef::Null => Value::Null,
        ValueRef::Integer(i) => json!(i),
        ValueRef::Real(f) => json!(f),
        ValueRef::Text(t) => Value::String(String::from_utf8_lossy(t).into_owned()),
        ValueRef::Blob(b) => Value::String(String::from_utf8_lossy(b).into_owned()),
    }
}

/// `ops_writer.write`: stage beside the target, fsync, then rename (or link when it must not exist).
pub fn write_private(path: &Path, data: &[u8], exclusive: bool) -> Result<(), Error> {
    use std::io::Write as _;
    let io = |e: std::io::Error| Error::new("storage", e.to_string());
    let parent = path
        .parent()
        .ok_or_else(|| Error::new("storage", "no parent"))?;
    let staged = parent.join(format!(".tmp{}", random_hex()));
    let result = (|| {
        let mut f = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&staged)
            .map_err(io)?;
        f.write_all(data).map_err(io)?;
        f.sync_all().map_err(io)?;
        if exclusive {
            fs::hard_link(&staged, path).map_err(io)
        } else {
            fs::rename(&staged, path).map_err(io)
        }
    })();
    if exclusive || result.is_err() {
        let _ = fs::remove_file(&staged);
    }
    result
}

/// `ops_writer.private`: a small owner-only regular file with one link.
fn private(path: &Path) -> Result<String, Error> {
    let st = fs::symlink_metadata(path).map_err(|_| Error::new("UNSAFE_CREDENTIAL", ""))?;
    let ok = st.file_type().is_file()
        && !st.file_type().is_symlink()
        && !st.file_type().is_socket()
        && st.uid() == current_uid()
        && st.nlink() == 1
        && st.mode() & 0o077 == 0
        && st.len() <= 65536;
    require(ok, "UNSAFE_CREDENTIAL", "")?;
    Ok(fs::read_to_string(path)
        .map_err(|_| Error::new("UNSAFE_CREDENTIAL", ""))?
        .trim()
        .to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stored_values_must_round_trip_exactly() {
        assert_eq!(
            stored(r#"{"a":1,"b":[true,null,"x"]}"#).unwrap(),
            json!({"a":1,"b":[true,null,"x"]})
        );
        assert_eq!(stored("1.5").unwrap(), json!(1.5));
        // Beyond 64 bits, uncanonical, or not JSON: Python must serve it.
        for text in [
            "18446744073709551616",
            r#"{"b":1,"a":2}"#,
            "NaN",
            "1E5",
            "{",
        ] {
            assert_eq!(stored(text).unwrap_err().code, FALLBACK, "{text}");
        }
    }

    #[test]
    fn safe_matches_the_python_pattern() {
        for ok in ["a", "A-1_b.c", &"x".repeat(100)] {
            assert!(safe(ok).is_ok(), "{ok}");
        }
        for bad in ["", "-a", ".a", "a..b", "a/b", "é", &"x".repeat(101)] {
            assert!(safe(bad).is_err(), "{bad}");
        }
    }
}

#[cfg(all(test, not(feature = "shadow")))]
mod shipped {
    #[test]
    #[allow(unsafe_code)]
    fn shipped_builds_ignore_the_shadow_clock() {
        // SAFETY: this test is the only reader of these variables.
        unsafe {
            std::env::set_var("MW_SHADOW_CLOCK", "7");
            std::env::set_var("MW_SHADOW_SEED", "x");
        }
        assert_ne!(super::now(), 7);
        assert_ne!(super::uid(), super::uid());
    }
}
