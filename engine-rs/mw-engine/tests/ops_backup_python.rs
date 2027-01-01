//! `backup`, `offboard` and `restore` (engine/ops.py) compared with Python on real homes, with
//! the real `age` binary and offline keys. Python builds the source home (`engine/controller.py`)
//! with a project, a ticket, a prepared workspace holding drafts and a few files in every exported
//! directory. The home is saved and put back before each run, so Python and Rust read the same
//! bytes at the same paths.
//!
//! - Seal: Python's and Rust's archives of the same snapshot decrypt to the same tar, member by
//!   member (headers, PAX records and data), except the mtimes of the files each export writes
//!   itself (`restore.json`, `state.db` and the copied drafts) and the SQLite header fields that
//!   name the library that wrote the copy. Each rehearsal archive holds the same compressed bytes
//!   as its primary.
//! - Round trips: each archive (Python's and Rust's) is restored by Python and by Rust into the same
//!   fresh home; the replies, the records, events and requests, every file and the writer fence
//!   must be identical, and Python's and Rust's archives must restore to the same state.
//! - Readback (#265): after Python restores, each side answers the same request (also with the
//!   archive offline) with the original reply, a changed archive or operation under that request
//!   with a conflict, a new request with a refusal, and an archived request with its own reply;
//!   none of them changes the home or the fence. After a stop
//!   between the database commit and the writer transfer both refuse without credit; after a stop
//!   just past the transfer both read the reply back. A request first sent with an explicit target
//!   is refused under that stale target and reads back under the restored instance. A later
//!   archive of the replacement, restored into a second home, refuses the earlier request ID and
//!   answers that request with what it actually produced, never as a success of the new writer,
//!   also when its success was copied verbatim as readers up to 1.40.48 do.
//! - Refusals: wrong identity, tampered archive, wrong checksum, crafted manifests, writer authority
//!   held by another process, fenced or offline authority, a home that is not fresh, a request ID
//!   the archive already holds, a checked restore with the wrong audit boundary: the same reply and
//!   the same remaining state from both.
//! - Offboard: both retire the same home and leave the same records, fence, keys and manifests.
//!
//! One test function, so this process sets MW_SHADOW_CLOCK and the controller's umask (077) once
//! before any thread reads them. The test skips when `age` or `age-keygen` is not installed.

use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fs;
use std::io::Write;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::os::unix::io::AsRawFd;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

/// The comparison clock: an hour after the source homes are built on the real clock, so leases
/// and budgets they recorded are still current.
fn clock() -> i64 {
    static CLOCK: std::sync::OnceLock<i64> = std::sync::OnceLock::new();
    *CLOCK.get_or_init(|| {
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs();
        i64::try_from(now).unwrap() + 3600
    })
}

fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .unwrap()
}

fn sha(data: &[u8]) -> String {
    Sha256::digest(data)
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

/// The shipped controller with the real clock: builds source homes only.
fn controller(home: &Path, q: Value) -> Value {
    let mut child = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root().join("engine/controller.py"))
        .env("MW_HOME", home)
        .env_remove("MW_SHADOW_CLOCK")
        .env_remove("MW_SHADOW_SEED")
        .current_dir(root())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let mut q = q;
    q["schema"] = json!(1);
    child
        .stdin
        .take()
        .unwrap()
        .write_all(q.to_string().as_bytes())
        .unwrap();
    let out = child.wait_with_output().unwrap();
    let r: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(r["ok"], json!(true), "building the home: {r}");
    r
}

/// Python's side of a comparison: the controller with the shadow clock and seeded IDs.
fn python(home: &Path, q: &Value, seed: &str) -> Value {
    let mut child = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root().join("engine-rs/shadow/python_entry.py"))
        .arg(root().join("engine"))
        .env("MW_HOME", home)
        .env("MW_SHADOW_CLOCK", clock().to_string())
        .env("MW_SHADOW_SEED", seed)
        .current_dir(root())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(q.to_string().as_bytes())
        .unwrap();
    let out = child.wait_with_output().unwrap();
    serde_json::from_slice(&out.stdout)
        .unwrap_or_else(|_| panic!("python reply: {}", String::from_utf8_lossy(&out.stdout)))
}

/// Rust's side: `mw_engine::invoke` in this process, with the same seed.
fn rust(home: &Path, q: &Value, seed: &str) -> Value {
    // SAFETY: one test function; no other thread reads the environment meanwhile.
    unsafe { std::env::set_var("MW_SHADOW_SEED", seed) };
    match mw_engine::invoke(q, &root(), home, false) {
        Some(r) => r,
        None => panic!("Rust handed {q} to Python"),
    }
}

fn run(cmd: &mut Command) -> Vec<u8> {
    let out = cmd.output().unwrap();
    assert!(out.status.success(), "{cmd:?}: {out:?}");
    out.stdout
}

/// `cp -Rp`: modes and mtimes kept, so both twins read the same tree.
fn copy(from: &Path, to: &Path) {
    let _ = fs::remove_dir_all(to);
    run(Command::new("cp").arg("-Rp").arg(from).arg(to));
}

/// Every file under `dir` (path, mode, content digest) and every directory (path, mode), with
/// SQLite files replaced by a dump of their tables.
fn tree(dir: &Path) -> BTreeMap<String, Value> {
    fn walk(base: &Path, dir: &Path, out: &mut BTreeMap<String, Value>) {
        let Ok(read) = fs::read_dir(dir) else {
            return;
        };
        for entry in read.map(Result::unwrap) {
            let path = entry.path();
            let rel = path
                .strip_prefix(base)
                .unwrap()
                .to_string_lossy()
                .into_owned();
            let meta = fs::symlink_metadata(&path).unwrap();
            let mode = meta.mode() & 0o7777;
            if meta.is_dir() {
                out.insert(format!("{rel}/"), json!(format!("{mode:o}")));
                walk(base, &path, out);
            } else if rel.ends_with("state.db") {
                out.insert(rel, json!({"mode": format!("{mode:o}"), "db": dump(&path)}));
            } else if rel.ends_with("state.db-wal") || rel.ends_with("state.db-shm") {
                continue;
            } else if rel.ends_with(".git/index") {
                // Git's index records inode numbers and change times: each run's own.
                out.insert(
                    rel,
                    json!({"mode": format!("{mode:o}"), "data": "<git index>"}),
                );
            } else if meta.file_type().is_symlink() {
                out.insert(rel, json!({"link": fs::read_link(&path).unwrap()}));
            } else {
                let data = fs::read(&path).unwrap();
                let shown = match String::from_utf8(data.clone()) {
                    Ok(s) if s.len() < 400 => json!(s),
                    _ => json!(sha(&data)),
                };
                out.insert(rel, json!({"mode": format!("{mode:o}"), "data": shown}));
            }
        }
    }
    let mut out = BTreeMap::new();
    walk(dir, dir, &mut out);
    out
}

fn dump(db: &Path) -> Value {
    let c = rusqlite::Connection::open_with_flags(db, rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY)
        .unwrap();
    let mut out = serde_json::Map::new();
    let version: i64 = c
        .query_row("pragma user_version", [], |r| r.get(0))
        .unwrap();
    out.insert("user_version".into(), json!(version));
    for (tbl, order) in [
        ("records", "kind, id"),
        ("events", "seq"),
        ("requests", "id"),
    ] {
        let mut stmt = c
            .prepare(&format!("select * from {tbl} order by {order}"))
            .unwrap();
        let width = stmt.column_count();
        let rows: Vec<Value> = stmt
            .query_map([], |r| {
                let mut row = Vec::new();
                for i in 0..width {
                    row.push(match r.get_ref(i)? {
                        rusqlite::types::ValueRef::Null => Value::Null,
                        rusqlite::types::ValueRef::Integer(n) => json!(n),
                        rusqlite::types::ValueRef::Real(f) => json!(f),
                        rusqlite::types::ValueRef::Text(t) => {
                            json!(String::from_utf8_lossy(t))
                        }
                        rusqlite::types::ValueRef::Blob(b) => json!(format!("blob:{}", sha(b))),
                    });
                }
                Ok(Value::Array(row))
            })
            .unwrap()
            .map(Result::unwrap)
            .collect();
        out.insert(tbl.into(), Value::Array(rows));
    }
    Value::Object(out)
}

/// The members of a ustar/PAX stream: (pax records, header block, data).
struct Member {
    pax: Vec<(String, String)>,
    header: Vec<u8>,
    data: Vec<u8>,
}

impl Member {
    fn name(&self) -> String {
        if let Some((_, v)) = self.pax.iter().find(|(k, _)| k == "path") {
            return v.clone();
        }
        let end = self.header[..100]
            .iter()
            .position(|b| *b == 0)
            .unwrap_or(100);
        String::from_utf8_lossy(&self.header[..end]).into_owned()
    }
}

fn octal(field: &[u8]) -> usize {
    let s: String = field
        .iter()
        .take_while(|b| **b != 0 && **b != b' ')
        .map(|b| *b as char)
        .collect();
    usize::from_str_radix(s.trim(), 8).unwrap_or(0)
}

fn members(tar: &[u8]) -> (Vec<Member>, usize) {
    let mut out = Vec::new();
    let mut at = 0;
    let mut pax = Vec::new();
    loop {
        let header = &tar[at..at + 512];
        if header.iter().all(|b| *b == 0) {
            break;
        }
        let size = octal(&header[124..136]);
        let data = tar[at + 512..at + 512 + size].to_vec();
        at += 512 + size.div_ceil(512) * 512;
        if header[156] == b'x' {
            let mut rest = &data[..];
            while !rest.is_empty() {
                let space = rest.iter().position(|b| *b == b' ').unwrap();
                let len: usize = std::str::from_utf8(&rest[..space])
                    .unwrap()
                    .parse()
                    .unwrap();
                let record = String::from_utf8_lossy(&rest[space + 1..len - 1]).into_owned();
                let (k, v) = record.split_once('=').unwrap();
                pax.push((k.to_string(), v.to_string()));
                rest = &rest[len..];
            }
            continue;
        }
        out.push(Member {
            pax: std::mem::take(&mut pax),
            header: header.to_vec(),
            data,
        });
    }
    (out, tar.len())
}

/// Decrypt an archive and split the gzip member: (header, tar).
fn open_archive(file: &Path, identity: &Path) -> (Vec<u8>, Vec<u8>) {
    let gz = run(Command::new("age")
        .arg("-d")
        .arg("-i")
        .arg(identity)
        .arg(file));
    assert_eq!(&gz[..4], b"\x1f\x8b\x08\x00");
    assert_eq!(
        &gz[8..10],
        b"\x04\xff",
        "level 1 and Unix, as Python's GzipFile writes"
    );
    let tar = miniz_oxide::inflate::decompress_to_vec(&gz[10..gz.len() - 8]).unwrap();
    let crc = u32::from_le_bytes(gz[gz.len() - 8..gz.len() - 4].try_into().unwrap());
    let size = u32::from_le_bytes(gz[gz.len() - 4..].try_into().unwrap());
    assert_eq!(size as usize, tar.len() & 0xffff_ffff);
    let _ = crc;
    (gz, tar)
}

/// Written fresh by each export, so their mtimes are each run's own.
fn fresh(name: &str) -> bool {
    name == "restore.json" || name == "state.db" || name.starts_with("workspaces")
}

/// Compare two decrypted archives member by member and return what differed in the SQLite copy.
fn same_tar(py: &[u8], rs: &[u8]) -> Vec<usize> {
    let (a, _) = members(py);
    let (b, _) = members(rs);
    let names = |m: &[Member]| m.iter().map(Member::name).collect::<Vec<_>>();
    assert_eq!(names(&a), names(&b), "member order");
    let mut db = Vec::new();
    for (x, y) in a.iter().zip(&b) {
        let name = x.name();
        let mask = |m: &Member| {
            let mut h = m.header.clone();
            let mut pax = m.pax.clone();
            // Checksums cover the mtime field.
            h[148..156].fill(0);
            if fresh(&name) {
                h[136..148].fill(0);
                pax.retain(|(k, _)| k != "mtime");
            }
            (h, pax)
        };
        assert_eq!(mask(x), mask(y), "header of {name}");
        if !fresh(&name) {
            assert_eq!(x.header, y.header, "header of {name}");
        }
        if name == "state.db" {
            assert_eq!(x.data.len(), y.data.len());
            db = (0..x.data.len())
                .filter(|i| x.data[*i] != y.data[*i])
                .collect();
        } else {
            assert_eq!(x.data, y.data, "data of {name}");
        }
    }
    db
}

struct Keys {
    identity: [PathBuf; 3],
    recipient: [String; 3],
}

fn keys(dir: &Path) -> Keys {
    let mut identity = Vec::new();
    let mut recipient = Vec::new();
    for n in 0..3 {
        let path = dir.join(format!("key{n}.txt"));
        run(Command::new("age-keygen").arg("-o").arg(&path));
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
        let public = run(Command::new("age-keygen").arg("-y").arg(&path));
        recipient.push(String::from_utf8(public).unwrap().trim().to_string());
        identity.push(path);
    }
    Keys {
        identity: identity.try_into().unwrap(),
        recipient: recipient.try_into().unwrap(),
    }
}

fn available(tool: &str) -> bool {
    Command::new(tool)
        .arg("--version")
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .is_ok()
}

/// A source home with a project, a ticket, a prepared workspace with drafts and one file in each
/// exported directory. `claim`: an active attempt (no offboard then).
fn source(inst: &Path, claim: bool) -> PathBuf {
    fs::create_dir_all(inst).unwrap();
    fs::set_permissions(inst, fs::Permissions::from_mode(0o700)).unwrap();
    let home = inst.join("home");
    controller(&home, json!({"op": "setup", "args": {}}));
    // A known request ID travels in every archive of this home.
    controller(
        &home,
        json!({"op": "project.create", "request": "prior-1", "args": {"id": "portal"}}),
    );
    let t = controller(
        &home,
        json!({"op": "ticket.submit", "args": {
            "project": "portal", "title": "verify", "acceptance": ["healthy"],
            "verification": {"healthy": ["product"]}, "scope": ["app.py"], "authorized": true}}),
    );
    let ticket = t["result"]["id"].as_str().unwrap().to_string();
    fs::write(home.join("logs/extra.log"), "line\n").unwrap();
    fs::create_dir_all(home.join("intelligence/notes")).unwrap();
    fs::write(
        home.join("intelligence/notes/caf\u{e9}.md"),
        "unicode name\n",
    )
    .unwrap();
    fs::write(
        home.join("intelligence/notes/long-".to_string() + &"n".repeat(120)),
        "x",
    )
    .unwrap();
    if claim {
        let a = controller(&home, json!({"op": "claim", "args": {"ticket": ticket}}));
        let attempt = a["result"]["id"].as_str().unwrap().to_string();
        let w = controller(
            &home,
            json!({"op": "git.prepare", "args": {"ticket": ticket, "attempt": attempt}}),
        );
        let repo = PathBuf::from(w["result"]["paths"]["app"].as_str().unwrap());
        fs::write(repo.join("notes.txt"), "hello\n").unwrap();
        fs::write(repo.join("copy.txt"), "hello\n").unwrap();
        fs::create_dir_all(repo.join("src")).unwrap();
        fs::write(repo.join("src/run.sh"), "#!/bin/sh\necho hi\n").unwrap();
        fs::set_permissions(repo.join("src/run.sh"), fs::Permissions::from_mode(0o755)).unwrap();
    }
    home
}

/// A fresh restore target with its own writer fence, built by Python with a fixed seed.
fn target(inst: &Path) -> PathBuf {
    fs::create_dir_all(inst).unwrap();
    fs::set_permissions(inst, fs::Permissions::from_mode(0o700)).unwrap();
    let home = inst.join("home");
    let r = python(
        &home,
        &json!({"op": "setup", "schema": 1, "args": {}}),
        "target",
    );
    assert_eq!(r["ok"], json!(true), "{r}");
    home
}

/// Replace the run-specific strings (archive digests, archive names) with placeholders.
fn neutral(v: &Value, swaps: &[(String, String)]) -> Value {
    let mut text = v.to_string();
    for (from, to) in swaps {
        text = text.replace(from, to);
    }
    serde_json::from_str(&text).unwrap()
}

struct Twins {
    /// The saved source instance (home and fences) and the live path it is put back to.
    saved: PathBuf,
    live: PathBuf,
    /// The saved fresh target instance and its live path.
    target_saved: PathBuf,
    target_live: PathBuf,
}

impl Twins {
    fn reset(&self) {
        copy(&self.saved, &self.live);
        copy(&self.target_saved, &self.target_live);
    }

    fn target_home(&self) -> PathBuf {
        self.target_live.join("home")
    }

    /// Everything a restore may change: the target instance and the source fences.
    fn state(&self) -> Value {
        json!({
            "target": tree(&self.target_live),
            "fences": tree(&self.live.join(".mw-fences")),
        })
    }

    /// Run one request on each side from the same starting point, compare replies and state.
    fn compare(&self, label: &str, q: &Value, before: impl Fn()) -> Value {
        self.reset();
        before();
        let py = python(&self.target_home(), q, "restore");
        let py_state = self.state();
        self.reset();
        before();
        let rs = rust(&self.target_home(), q, "restore");
        let rs_state = self.state();
        same(&rs, &py, &format!("{label}: reply"));
        same(&rs_state, &py_state, &format!("{label}: state"));
        eprintln!(
            "restore {label}: {} {}",
            py["reason"],
            py.get("message").cloned().unwrap_or(Value::Null)
        );
        py
    }
}

/// Re-pack a decrypted archive with Python's tarfile, `meta` statements applied to the parsed
/// manifest and `member` statements to each member `m` (with its bytes in `data`), and encrypt it
/// again.
fn craft(tar: &[u8], dir: &Path, name: &str, meta: &str, member: &str, recipient: &str) -> PathBuf {
    let plain = dir.join(format!("{name}.tar"));
    fs::write(&plain, tar).unwrap();
    let out = dir.join(format!("{name}.tgz"));
    let indent = |code: &str, by: &str| {
        code.lines()
            .map(|l| format!("{by}{l}\n"))
            .collect::<String>()
    };
    let script = format!(
        "import gzip, io, json, sys, tarfile\n\
         src = tarfile.open(sys.argv[1])\n\
         dst = tarfile.open(fileobj=gzip.GzipFile(sys.argv[2], 'wb', compresslevel=1), mode='w')\n\
         for m in src.getmembers():\n\
         \x20   data = src.extractfile(m).read()\n\
         \x20   if m.name == 'restore.json':\n\
         \x20       meta = json.loads(data)\n\
         {}\
         \x20       data = json.dumps(meta).encode()\n\
         {}\
         \x20   m.size = len(data)\n\
         \x20   m.pax_headers = {{k: v for k, v in m.pax_headers.items() if k != 'path'}}\n\
         \x20   dst.addfile(m, io.BytesIO(data) if m.isfile() else None)\n\
         dst.close()\n\
         dst.fileobj.close()\n",
        indent(if meta.is_empty() { "pass" } else { meta }, "        "),
        indent(if member.is_empty() { "pass" } else { member }, "    "),
    );
    run(Command::new("python3")
        .args(["-I", "-c", &script])
        .arg(&plain)
        .arg(&out));
    let sealed = dir.join(format!("{name}.age"));
    let gz = fs::File::open(&out).unwrap();
    run(Command::new("age")
        .args(["-r", recipient, "-o"])
        .arg(&sealed)
        .stdin(gz));
    sealed
}

/// After `neutral`: hide each backup receipt (its byte counts are each archive's own) and the
/// event chain from the first event that names an archive on.
fn unchain(db: &mut Value) {
    for row in db["records"].as_array_mut().unwrap() {
        if row[0] == "backup" {
            row[2] = json!("<receipt>");
        }
    }
    let mut chained = false;
    for row in db["events"].as_array_mut().unwrap() {
        if row[1] == "backup" {
            row[5] = json!("<receipt>");
        }
        let data = row[5].as_str().unwrap_or("");
        chained |= row[1] == "backup" || data.contains("<sha256>");
        if chained {
            row[6] = json!("<chained>");
            row[7] = json!("<chained>");
        }
    }
    for row in db["requests"].as_array_mut().unwrap() {
        row[1] = json!("<fingerprint>");
    }
}

/// Assert equality, reporting the differing paths rather than both whole values.
fn same(left: &Value, right: &Value, label: &str) {
    fn walk(a: &Value, b: &Value, path: String, out: &mut Vec<String>) {
        match (a, b) {
            (Value::Object(x), Value::Object(y)) => {
                for k in x.keys().chain(y.keys().filter(|k| !x.contains_key(*k))) {
                    let null = Value::Null;
                    walk(
                        x.get(k).unwrap_or(&null),
                        y.get(k).unwrap_or(&null),
                        format!("{path}/{k}"),
                        out,
                    );
                }
            }
            (Value::Array(x), Value::Array(y)) if x.len() == y.len() => {
                for (i, (p, q)) in x.iter().zip(y).enumerate() {
                    walk(p, q, format!("{path}[{i}]"), out);
                }
            }
            _ if a != b => {
                let cut = |v: &Value| v.to_string().chars().take(700).collect::<String>();
                out.push(format!(
                    "{path}:\n  rust:   {}\n  python: {}",
                    cut(a),
                    cut(b)
                ));
            }
            _ => {}
        }
    }
    let mut out = Vec::new();
    walk(left, right, String::new(), &mut out);
    assert!(
        out.is_empty(),
        "{label}:\n{}",
        out.into_iter().take(12).collect::<Vec<_>>().join("\n")
    );
}

fn file_sha(path: &Path) -> String {
    sha(&fs::read(path).unwrap())
}

#[test]
fn backup_and_restore_match_python() {
    if !available("age") || !available("age-keygen") {
        eprintln!("SKIP: age or age-keygen is not installed");
        return;
    }
    // SAFETY: set once, before any thread reads it.
    unsafe { std::env::set_var("MW_SHADOW_CLOCK", clock().to_string()) };
    // As controller.py's `__main__` (and every host of `invoke`) does before serving: Git and
    // other children inherit it.
    // SAFETY: umask only changes this process's file creation mask.
    unsafe { libc::umask(0o077) };
    let scratch = std::env::temp_dir().join(format!("mw-seal-{}", std::process::id()));
    let _ = fs::remove_dir_all(&scratch);
    fs::create_dir_all(&scratch).unwrap();
    let scratch = scratch.canonicalize().unwrap();
    struct Cleanup(PathBuf);
    impl Drop for Cleanup {
        fn drop(&mut self) {
            if std::env::var_os("MW_SEAL_KEEP").is_none() {
                let _ = fs::remove_dir_all(&self.0);
            }
        }
    }
    let _cleanup = Cleanup(scratch.clone());
    let k = keys(&scratch);
    let out = scratch.join("out");
    fs::create_dir_all(&out).unwrap();

    // The source: built once, saved, and put back before each export.
    let live = scratch.join("inst");
    let home = source(&live, true);
    let saved = scratch.join("inst.saved");
    copy(&live, &saved);
    let target_live = scratch.join("fresh");
    target(&target_live);
    let target_saved = scratch.join("fresh.saved");
    copy(&target_live, &target_saved);
    let twins = Twins {
        saved: saved.clone(),
        live: live.clone(),
        target_saved,
        target_live,
    };

    // ---- Seal: the same snapshot through both exports.
    let backup = |side: &str| {
        json!({"op": "backup", "schema": 1, "request": "backup-1", "args": {
            "output": out.join(format!("{side}.age")),
            "recipient": k.recipient[0],
            "rehearsal": {"output": out.join(format!("{side}-rehearsal.age")),
                          "recipient": k.recipient[1]},
        }})
    };
    copy(&saved, &live);
    let py_backup = python(&home, &backup("py"), "backup");
    assert_eq!(py_backup["ok"], json!(true), "{py_backup}");
    let py_after = tree(&live);
    copy(&saved, &live);
    let rs_backup = rust(&home, &backup("rs"), "backup");
    assert_eq!(rs_backup["ok"], json!(true), "{rs_backup}");
    let rs_after = tree(&live);
    let (py_sha, rs_sha) = (
        py_backup["result"]["sha256"].as_str().unwrap().to_string(),
        rs_backup["result"]["sha256"].as_str().unwrap().to_string(),
    );
    assert_eq!(py_sha, file_sha(&out.join("py.age")));
    assert_eq!(rs_sha, file_sha(&out.join("rs.age")));
    let swaps = |extra: &[(String, String)]| {
        let mut v = vec![
            (py_sha.clone(), "<sha256>".to_string()),
            (rs_sha.clone(), "<sha256>".to_string()),
            (
                py_backup["result"]["rehearsal"]["sha256"]
                    .as_str()
                    .unwrap()
                    .to_string(),
                "<rehearsal>".to_string(),
            ),
            (
                rs_backup["result"]["rehearsal"]["sha256"]
                    .as_str()
                    .unwrap()
                    .to_string(),
                "<rehearsal>".to_string(),
            ),
            ("py.age".to_string(), "<side>.age".to_string()),
            ("rs.age".to_string(), "<side>.age".to_string()),
            (
                "py-rehearsal.age".to_string(),
                "<side>-rehearsal.age".to_string(),
            ),
            (
                "rs-rehearsal.age".to_string(),
                "<side>-rehearsal.age".to_string(),
            ),
        ];
        v.extend_from_slice(extra);
        v
    };
    // Byte counts follow the random age stanzas only by size; compare everything else.
    let mut py_reply = neutral(&py_backup, &swaps(&[]));
    let mut rs_reply = neutral(&rs_backup, &swaps(&[]));
    for r in [&mut py_reply, &mut rs_reply] {
        let result = r["result"].as_object_mut().unwrap();
        assert!(
            result
                .remove("bytes")
                .is_some_and(|b| b.as_u64().unwrap() > 0)
        );
        result["rehearsal"].as_object_mut().unwrap().remove("bytes");
    }
    assert_eq!(rs_reply, py_reply, "backup reply");
    // The ledger after each export: the backup record and its request carry the archive digest.
    let strip = |t: &BTreeMap<String, Value>| {
        let mut t = t.clone();
        let db = t.remove("home/state.db").unwrap();
        let mut db = neutral(&db, &swaps(&[]));
        unchain(&mut db["db"]);
        for row in db["db"]["requests"].as_array_mut().unwrap() {
            row[2] = json!("<reply>");
        }
        (t, db)
    };
    assert_eq!(
        strip(&rs_after),
        strip(&py_after),
        "source home after backup"
    );

    // The decrypted archives: one tar, compressed once for both recipients.
    let (py_gz, py_tar) = open_archive(&out.join("py.age"), &k.identity[0]);
    let (rs_gz, rs_tar) = open_archive(&out.join("rs.age"), &k.identity[0]);
    let (py_gz2, _) = open_archive(&out.join("py-rehearsal.age"), &k.identity[1]);
    let (rs_gz2, _) = open_archive(&out.join("rs-rehearsal.age"), &k.identity[1]);
    assert_eq!(py_gz, py_gz2, "Python rehearsal holds the same bytes");
    assert_eq!(rs_gz, rs_gz2, "Rust rehearsal holds the same bytes");
    let db_bytes = same_tar(&py_tar, &rs_tar);
    eprintln!(
        "seal: {} members, tar {} / {} bytes; state.db differs at {:?}",
        members(&py_tar).0.len(),
        py_tar.len(),
        rs_tar.len(),
        db_bytes
    );
    assert!(
        db_bytes.iter().all(|i| (92..100).contains(i)),
        "state.db copies differ outside the SQLite version fields: {db_bytes:?}"
    );
    let names: Vec<String> = members(&rs_tar).0.iter().map(Member::name).collect();
    assert!(
        names.iter().any(|n| n.ends_with("/src/run.sh")),
        "{names:?}"
    );
    assert!(names.contains(&"restore.json".to_string()));

    // ---- Backup refusals and failures, each from the same saved source.
    let stage = scratch.join("stage");
    fs::create_dir_all(&stage).unwrap();
    fs::set_permissions(&stage, fs::Permissions::from_mode(0o700)).unwrap();
    let stage_meta = fs::metadata(&stage).unwrap();
    let home_dev = fs::metadata(&home).unwrap().dev();
    let plan = |device: u64| {
        json!({"directory": stage, "device": device, "inode": stage_meta.ino(),
               "limit": 1u64 << 40, "reserve": 1u64 << 20})
    };
    let bout = scratch.join("backup-out");
    let base = |name: &str| json!({"output": bout.join(format!("{name}.age")), "recipient": k.recipient[0]});
    let with = |name: &str, extra: Value| {
        let mut a = base(name);
        for (key, v) in extra.as_object().unwrap() {
            a[key] = v.clone();
        }
        a
    };
    let repo = PathBuf::from(
        dump(&home.join("state.db"))["records"]
            .as_array()
            .unwrap()
            .iter()
            .find(|r| r[0] == "workspace")
            .map(|r| serde_json::from_str::<Value>(r[2].as_str().unwrap()).unwrap())
            .unwrap()["paths"]["app"]
            .as_str()
            .unwrap(),
    );
    type Before<'a> = Box<dyn Fn() + 'a>;
    let none = || -> Before { Box::new(|| {}) };
    let backup_cases: Vec<(&str, &str, Value, Before, &str)> = vec![
        (
            "inside-home",
            "backup",
            json!({"output": home.join("x.age"), "recipient": k.recipient[0]}),
            none(),
            "USE_OFFSITE_STORAGE",
        ),
        (
            "occupied",
            "backup",
            base("occupied"),
            Box::new(|| fs::write(bout.join("occupied.age"), "x").unwrap()),
            "EXPORT_OCCUPIED",
        ),
        (
            "bad-recipient",
            "backup",
            with("bad", json!({"recipient": "AGE1XYZ"})),
            none(),
            "INVALID_RECIPIENT",
        ),
        (
            "same-rehearsal",
            "backup",
            with(
                "same",
                json!({"rehearsal": {"output": bout.join("same-r.age"), "recipient": k.recipient[0]}}),
            ),
            none(),
            "INVALID_REHEARSAL",
        ),
        (
            "rehearsal-occupied",
            "backup",
            with(
                "ro",
                json!({"rehearsal": {"output": bout.join("ro.age"), "recipient": k.recipient[1]}}),
            ),
            none(),
            "EXPORT_OCCUPIED",
        ),
        (
            "material-unstaged",
            "backup",
            with("mat", json!({"material": {}})),
            none(),
            "INVALID_MATERIAL",
        ),
        (
            "expansion-unstaged",
            "backup",
            with("exp", json!({"expansion": {"limit": 5}})),
            none(),
            "INVALID_EXPANSION",
        ),
        (
            "scratch-unstaged",
            "backup",
            with("scr", json!({"scratch": plan(home_dev + 1)})),
            none(),
            "INVALID_SCRATCH",
        ),
        (
            "staged-same-device",
            "backup.staged",
            with("st1", json!({"scratch": plan(home_dev)})),
            none(),
            "INVALID_SCRATCH",
        ),
        (
            "staged",
            "backup.staged",
            with("st2", json!({"scratch": plan(home_dev + 1)})),
            none(),
            "",
        ),
        (
            "private-file",
            "backup",
            base("private"),
            Box::new(|| fs::write(home.join("repos/portal/.env"), "SECRET=1").unwrap()),
            "PRIVATE_FILES_REQUIRE_SEPARATE_CUSTODY",
        ),
        (
            "private-pem",
            "backup",
            base("pem"),
            Box::new(|| fs::write(home.join("intelligence/key.pem"), "PEM").unwrap()),
            "PRIVATE_FILES_REQUIRE_SEPARATE_CUSTODY",
        ),
        (
            "ignored-draft",
            "backup",
            base("ignored"),
            Box::new(|| {
                fs::write(repo.join(".gitignore"), "*.log\n").unwrap();
                fs::write(repo.join("debug.log"), "x").unwrap();
            }),
            "",
        ),
        (
            "draft-drift",
            "backup",
            base("drift"),
            Box::new(|| fs::write(repo.join("notes.txt"), "changed\n").unwrap()),
            "",
        ),
        (
            "unsafe-workspace",
            "backup",
            base("unsafe"),
            Box::new(|| {
                let moved = repo.with_file_name("moved");
                fs::rename(&repo, &moved).unwrap();
                std::os::unix::fs::symlink(&moved, &repo).unwrap();
            }),
            "workspace_changed",
        ),
        (
            "encryption-failed",
            "backup",
            with("enc", json!({"recipient": "age1qqqq"})),
            none(),
            "",
        ),
        (
            "release-key",
            "backup",
            base("release"),
            Box::new(|| fs::write(home.join("release.pub"), "key").unwrap()),
            "",
        ),
    ];
    for (label, op, args, before, reason) in &backup_cases {
        let q = json!({"op": op, "schema": 1, "request": format!("bk-{label}"), "args": args});
        let fresh_out = || {
            let _ = fs::remove_dir_all(&bout);
            fs::create_dir_all(&bout).unwrap();
        };
        copy(&saved, &live);
        fresh_out();
        before();
        let py = python(&home, &q, "backup");
        let py_state = json!({"inst": tree(&live), "out": tree(&bout)});
        // The same request again, from where the first left the home.
        let py_again = python(&home, &q, "backup-again");
        copy(&saved, &live);
        fresh_out();
        before();
        let rs = rust(&home, &q, "backup");
        let rs_state = json!({"inst": tree(&live), "out": tree(&bout)});
        let rs_again = rust(&home, &q, "backup-again");
        eprintln!(
            "backup {label}: {} {}",
            py["reason"],
            py.get("message").cloned().unwrap_or(Value::Null)
        );
        if py["ok"] == json!(true) {
            assert_eq!(rs["ok"], json!(true), "{label}: {rs}");
        } else {
            // An encryptor that rejects its recipient exits at once: the producer meets the closed
            // pipe (BrokenPipeError) unless the whole stream fit in the pipe first, when the exit
            // status refuses it (ENCRYPTION_FAILED). Both runtimes race alike.
            let failed = |r: &Value| {
                r["reason"] == json!("ENCRYPTION_FAILED")
                    || r["message"] == json!("BrokenPipeError")
            };
            if *label == "encryption-failed" && failed(&py) && failed(&rs) {
                eprintln!("  rust: {} {}", rs["reason"], rs["message"]);
            } else {
                same(&rs, &py, &format!("{label}: reply"));
            }
            same(&rs_state, &py_state, &format!("{label}: state"));
            // A failure after the request committed leaves it unanswered: the replay reconciles.
            same(&rs_again, &py_again, &format!("{label}: replay"));
            eprintln!(
                "  replay: {} {}",
                py_again["reason"],
                py_again.get("message").cloned().unwrap_or(Value::Null)
            );
        }
        if !reason.is_empty() {
            assert_eq!(py["reason"], json!(reason), "{label}");
        }
    }

    // ---- Round trips: each archive restored by each side into the same fresh home.
    let restore = |file: &Path, sha: &str| {
        json!({"op": "restore", "schema": 1, "request": "restore-1", "args": {
            "file": file, "sha256": sha, "identity": k.identity[0]}})
    };
    // The source home must be the Rust-exported one for the Rust archive's fence and paths: both
    // exports read the same saved source, so one reset serves both.
    let py_restored = twins.compare("restore-py", &restore(&out.join("py.age"), &py_sha), || {});
    assert_eq!(py_restored["ok"], json!(true), "{py_restored}");
    let state_py = twins.state();
    let rs_restored = twins.compare("restore-rs", &restore(&out.join("rs.age"), &rs_sha), || {});
    assert_eq!(rs_restored["ok"], json!(true), "{rs_restored}");
    let state_rs = twins.state();
    assert_eq!(
        neutral(&rs_restored, &swaps(&[])),
        neutral(&py_restored, &swaps(&[])),
        "Python's and Rust's archives restore alike"
    );
    let restored = |s: &Value| {
        let mut s = neutral(s, &swaps(&[]));
        unchain(&mut s["target"]["home/state.db"]["db"]);
        s
    };
    assert_eq!(restored(&state_rs), restored(&state_py), "restored state");
    // The restored drafts keep their modes and contents.
    let draft = state_rs["target"]
        .as_object()
        .unwrap()
        .iter()
        .find(|(k, _)| k.ends_with("/src/run.sh"))
        .map(|(_, v)| v.clone())
        .expect("restored draft");
    assert_eq!(draft["mode"], json!("700"));

    // Readback after a successful restore (#265). Python restores first; then, from that same
    // state, each side answers the follow-up request and must leave the same state.
    let replay_after = |label: &str, first: &Value, q: Value, offline: bool| {
        twins.reset();
        let first = python(&twins.target_home(), first, label);
        assert_eq!(first["ok"], json!(true));
        let after = twins.state();
        let saved_target = scratch.join("restored.saved");
        let saved_fences = scratch.join("fences.saved");
        copy(&twins.target_live, &saved_target);
        copy(&live.join(".mw-fences"), &saved_fences);
        // The archive and its identity can be gone: readback needs neither.
        let away = [
            (out.join("py.age"), scratch.join("py.age.away")),
            (k.identity[0].clone(), scratch.join("key0.away")),
        ];
        let hide = |on: bool| {
            if offline {
                for (here, there) in &away {
                    let (from, to) = if on { (here, there) } else { (there, here) };
                    fs::rename(from, to).unwrap();
                }
            }
        };
        hide(true);
        let py = python(&twins.target_home(), &q, label);
        let py_state = twins.state();
        copy(&saved_target, &twins.target_live);
        copy(&saved_fences, &live.join(".mw-fences"));
        assert_eq!(twins.state(), after);
        let rs = rust(&twins.target_home(), &q, label);
        let rs_state = twins.state();
        hide(false);
        same(&rs, &py, &format!("{label}: reply"));
        same(&rs_state, &py_state, &format!("{label}: state"));
        // No follow-up request changes the restored home or moves the writer again.
        same(&py_state, &after, &format!("{label}: unchanged"));
        eprintln!(
            "restore {label}: {} {}",
            py["reason"],
            py.get("message").cloned().unwrap_or(Value::Null)
        );
        (first, py)
    };
    let replay = |label: &str, q: Value, offline: bool| {
        replay_after(label, &restore(&out.join("py.age"), &py_sha), q, offline)
    };
    // The same request reads back the original reply, even with the archive offline, and names
    // the archive digest, the snapshot audit, the restored instance and the transferred fence.
    for (label, offline) in [("replay", false), ("offline", true)] {
        let (first, replayed) = replay(label, restore(&out.join("py.age"), &py_sha), offline);
        assert_eq!(replayed, first, "{label}");
        let result = &replayed["result"];
        assert_eq!(result["source"], json!(py_sha));
        assert_eq!(
            result["snapshot_audit"],
            py_backup["result"]["snapshot_audit"]
        );
        assert_eq!(result["instance"], replayed["instance"]);
        let auth: Value =
            serde_json::from_slice(&fs::read(twins.target_home().join("writer.json")).unwrap())
                .unwrap();
        let held = fs::read_to_string(auth["path"].as_str().unwrap()).unwrap();
        assert_eq!(result["fence"], json!(held));
    }
    // A changed archive digest or operation under the same request conflicts; a new request
    // meets a home that is no longer fresh.
    let (_, conflict) = replay("conflict", restore(&out.join("rs.age"), &rs_sha), false);
    assert_eq!(conflict["reason"], json!("request_conflict"));
    let mut checked_again = restore(&out.join("py.age"), &py_sha);
    checked_again["op"] = json!("restore.checked");
    checked_again["args"]["snapshot_audit"] = py_backup["result"]["snapshot_audit"].clone();
    let (_, conflict) = replay("checked-conflict", checked_again, false);
    assert_eq!(conflict["reason"], json!("request_conflict"));
    let mut again = restore(&out.join("py.age"), &py_sha);
    again["request"] = json!("restore-2");
    let (_, refused) = replay("not-fresh", again, false);
    assert_eq!(refused["reason"], json!("FRESH_INSTANCE_REQUIRED"));
    // An archived request keeps its own reply in the restored ledger.
    let (_, archived) = replay(
        "archived-request",
        json!({"op": "project.create", "schema": 1, "request": "prior-1", "args": {"id": "portal"}}),
        false,
    );
    assert_eq!(archived["ok"], json!(true), "{archived}");
    // Restricted callers (worker tokens) are still served by Python alone; its suite checks that
    // they never read the owner's restore reply (tests/test_restore_readback.py).

    // A request first sent with an explicit target: the restore adopts the archive's instance, so
    // that stale target stays refused, and the owner naming the current instance reads back.
    let instance_of = |home: &Path| {
        dump(&home.join("state.db"))["records"]
            .as_array()
            .unwrap()
            .iter()
            .find(|r| r[0] == "system" && r[1] == "instance")
            .map(|r| serde_json::from_str::<Value>(r[2].as_str().unwrap()).unwrap()["uuid"].clone())
            .unwrap()
    };
    let mut targeted = restore(&out.join("py.age"), &py_sha);
    targeted["target"] = instance_of(&twins.target_saved.join("home"));
    let (_, stale) = replay_after("targeted-stale", &targeted, targeted.clone(), false);
    assert_eq!(stale["reason"], json!("wrong_instance"));
    assert!(stale.get("result").is_none());
    let mut current = targeted.clone();
    current["target"] = instance_of(&saved.join("home"));
    let (first, readback) = replay_after("targeted-current", &targeted, current, false);
    assert_eq!(first["ok"], json!(true), "{first}");
    assert_eq!(readback, first);

    // A later archive of the replacement carries the earlier restore's request row. Restored
    // into a second fresh home, that request never claims this home's writer.
    twins.reset();
    let earlier = python(
        &twins.target_home(),
        &restore(&out.join("py.age"), &py_sha),
        "chain",
    );
    assert_eq!(earlier["ok"], json!(true), "{earlier}");
    let later = python(
        &twins.target_home(),
        &json!({"op": "backup", "schema": 1, "request": "backup-2", "args": {
            "output": out.join("later.age"), "recipient": k.recipient[0]}}),
        "chain-backup",
    );
    assert_eq!(later["ok"], json!(true), "{later}");
    let later_sha = later["result"]["sha256"].as_str().unwrap().to_string();
    let chain_fences = scratch.join("chain-fences.saved");
    copy(&live.join(".mw-fences"), &chain_fences);
    let second_live = scratch.join("second");
    fs::create_dir_all(&second_live).unwrap();
    fs::set_permissions(&second_live, fs::Permissions::from_mode(0o700)).unwrap();
    let r = python(
        &second_live.join("home"),
        &json!({"op": "setup", "schema": 1, "args": {}}),
        "second",
    );
    assert_eq!(r["ok"], json!(true), "{r}");
    let second_saved = scratch.join("second.saved");
    copy(&second_live, &second_saved);
    let chain = |label: &str, first: Option<&Value>, edit: &dyn Fn(), q: &Value| {
        let state =
            || json!({"target": tree(&second_live), "fences": tree(&live.join(".mw-fences"))});
        copy(&second_saved, &second_live);
        copy(&chain_fences, &live.join(".mw-fences"));
        if let Some(first) = first {
            let r = python(&second_live.join("home"), first, label);
            assert_eq!(r["ok"], json!(true), "{label}: {r}");
        }
        edit();
        let before = state();
        let (held_target, held_fences) = (
            scratch.join("held.saved"),
            scratch.join("held-fences.saved"),
        );
        copy(&second_live, &held_target);
        copy(&live.join(".mw-fences"), &held_fences);
        let py = python(&second_live.join("home"), q, label);
        let py_state = state();
        copy(&held_target, &second_live);
        copy(&held_fences, &live.join(".mw-fences"));
        let rs = rust(&second_live.join("home"), q, label);
        let rs_state = state();
        same(&rs, &py, &format!("{label}: reply"));
        same(&rs_state, &py_state, &format!("{label}: state"));
        eprintln!("restore {label}: {} ok={}", py["reason"], py["ok"]);
        (py, py_state == before)
    };
    let later_restore = |request: &str| {
        let mut q = restore(&out.join("later.age"), &later_sha);
        q["request"] = json!(request);
        q
    };
    let (r, unchanged) = chain("chain-collision", None, &|| {}, &later_restore("restore-1"));
    assert_eq!(r["reason"], json!("REQUEST_ID_IN_ARCHIVE"));
    assert!(unchanged);
    let (current, _) = chain("chain-restore", None, &|| {}, &later_restore("restore-3"));
    assert_eq!(current["ok"], json!(true), "{current}");
    assert_eq!(current["result"]["source"], json!(later_sha));
    assert_ne!(current["result"]["fence"], earlier["result"]["fence"]);
    let (old, unchanged) = chain(
        "chain-earlier",
        Some(&later_restore("restore-3")),
        &|| {},
        &restore(&out.join("py.age"), &py_sha),
    );
    assert_eq!(old["ok"], json!(false), "{old}");
    assert_eq!(old["reason"], json!("RESTORED_ELSEWHERE"));
    assert_eq!(old["result"], earlier["result"]);
    assert!(unchanged);
    let (r, unchanged) = chain(
        "chain-conflict",
        Some(&later_restore("restore-3")),
        &|| {},
        &later_restore("restore-1"),
    );
    assert_eq!(r["reason"], json!("request_conflict"));
    assert!(unchanged);
    // Readers up to 1.40.48 copy the archived success verbatim: both engines check the stored
    // fence against the live writer at replay and never answer it as a success.
    let mut unfenced = earlier.clone();
    unfenced["result"].as_object_mut().unwrap().remove("fence");
    for (label, copied) in [
        ("chain-verbatim", &earlier),
        ("chain-verbatim-unfenced", &unfenced),
    ] {
        let write = || {
            let db = rusqlite::Connection::open(second_live.join("home/state.db")).unwrap();
            let text = mw_core::canonical(copied).unwrap();
            let n = db
                .execute(
                    "update requests set response=? where id='owner/owner/restore-1'",
                    [text],
                )
                .unwrap();
            assert_eq!(n, 1);
        };
        let (old, unchanged) = chain(
            label,
            Some(&later_restore("restore-3")),
            &write,
            &restore(&out.join("py.age"), &py_sha),
        );
        assert_eq!(old["ok"], json!(false), "{label}: {old}");
        assert_eq!(old["reason"], json!("RESTORED_ELSEWHERE"));
        assert_eq!(old["result"], copied["result"]);
        assert!(unchanged);
    }

    // Python stops between the database commit and the writer transfer, or just after
    // publishing it; then each side answers the same request from that state.
    let authority = {
        let auth: Value =
            serde_json::from_slice(&fs::read(saved.join("home/writer.json")).unwrap()).unwrap();
        PathBuf::from(auth["path"].as_str().unwrap())
    };
    let stop = |label: &str, when: &str| {
        twins.reset();
        let program = r#"
import os, runpy, signal, sys
engine, authority, when, script = sys.argv[1:]
sys.path.insert(0, engine)
import ops_writer
replace = os.replace
def stop(*a, **kw):
    os.kill(os.getpid(), signal.SIGKILL)
def interrupted(src, dst, *a, **kw):
    if os.fspath(dst) != authority:
        return replace(src, dst, *a, **kw)
    if when == "published":
        replace(src, dst, *a, **kw)
    stop()
if when == "committed":
    ops_writer.transfer = stop
else:
    os.replace = interrupted
runpy.run_path(script, run_name="__main__")
"#;
        let q = restore(&out.join("py.age"), &py_sha);
        let mut child = Command::new("python3")
            .args(["-I", "-B", "-c", program])
            .arg(root().join("engine"))
            .arg(&authority)
            .arg(when)
            .arg(root().join("engine/controller.py"))
            .env("MW_HOME", twins.target_home())
            .current_dir(root())
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .unwrap();
        child
            .stdin
            .take()
            .unwrap()
            .write_all(q.to_string().as_bytes())
            .unwrap();
        let out = child.wait_with_output().unwrap();
        use std::os::unix::process::ExitStatusExt;
        assert_eq!(out.status.signal(), Some(libc::SIGKILL), "{label}");
        assert!(out.stdout.is_empty(), "{label}");
        let after = twins.state();
        let saved_target = scratch.join("stopped.saved");
        let saved_fences = scratch.join("stopped-fences.saved");
        copy(&twins.target_live, &saved_target);
        copy(&live.join(".mw-fences"), &saved_fences);
        let py = python(&twins.target_home(), &q, label);
        let py_state = twins.state();
        copy(&saved_target, &twins.target_live);
        copy(&saved_fences, &live.join(".mw-fences"));
        let rs = rust(&twins.target_home(), &q, label);
        let rs_state = twins.state();
        same(&rs, &py, &format!("{label}: reply"));
        same(&rs_state, &py_state, &format!("{label}: state"));
        same(&py_state, &after, &format!("{label}: unchanged"));
        eprintln!("restore {label}: {} ok={}", py["reason"], py["ok"]);
        py
    };
    // A stop before the transfer never earns credit for it: the home cannot open without the
    // fence it was to receive.
    for (label, when) in [
        ("stopped-committed", "committed"),
        ("stopped-marked", "marked"),
    ] {
        let r = stop(label, when);
        assert_eq!(r["ok"], json!(false), "{label}: {r}");
        assert_eq!(r["reason"], json!("WRITER_FENCED"), "{label}");
        assert!(r.get("result").is_none(), "{label}");
    }
    let r = stop("stopped-published", "published");
    assert_eq!(r["ok"], json!(true), "{r}");
    assert_eq!(r["result"]["source"], json!(py_sha));

    // ---- Refusals, each from the same starting point.
    let refuse = |label: &str, q: Value, before: &dyn Fn(), reason: &str| {
        let r = twins.compare(label, &q, before);
        assert_eq!(r["reason"], json!(reason), "{label}: {r}");
    };
    let mut wrong_key = restore(&out.join("py.age"), &py_sha);
    wrong_key["args"]["identity"] = json!(k.identity[2]);
    refuse("wrong-key", wrong_key, &|| {}, "BACKUP_DECRYPTION_FAILED");
    refuse(
        "wrong-sha",
        restore(&out.join("py.age"), &rs_sha),
        &|| {},
        "BACKUP_MISMATCH",
    );
    let mut tampered = fs::read(out.join("py.age")).unwrap();
    let middle = tampered.len() / 2;
    tampered[middle] ^= 0x40;
    fs::write(out.join("tampered.age"), &tampered).unwrap();
    refuse(
        "tampered",
        restore(&out.join("tampered.age"), &sha(&tampered)),
        &|| {},
        "BACKUP_DECRYPTION_FAILED",
    );
    refuse(
        "truncated",
        {
            let cut = &fs::read(out.join("py.age")).unwrap()[..200];
            fs::write(out.join("truncated.age"), cut).unwrap();
            restore(&out.join("truncated.age"), &sha(cut))
        },
        &|| {},
        "BACKUP_DECRYPTION_FAILED",
    );
    let mut loose = restore(&out.join("py.age"), &py_sha);
    let open_key = scratch.join("open-key.txt");
    fs::copy(&k.identity[0], &open_key).unwrap();
    fs::set_permissions(&open_key, fs::Permissions::from_mode(0o644)).unwrap();
    loose["args"]["identity"] = json!(open_key);
    let r = twins.compare("identity-mode", &loose, || {});
    assert_eq!(r["ok"], json!(false));
    let fence = {
        let auth: Value =
            serde_json::from_slice(&fs::read(saved.join("home/writer.json")).unwrap()).unwrap();
        PathBuf::from(auth["path"].as_str().unwrap())
    };
    // A target that already holds a project, made once so both sides meet the same one.
    twins.reset();
    let r = python(
        &twins.target_home(),
        &json!({"op": "project.create", "schema": 1, "args": {"id": "other"}}),
        "busy",
    );
    assert_eq!(r["ok"], json!(true), "{r}");
    let busy = scratch.join("busy.saved");
    copy(&twins.target_live, &busy);
    let held = std::cell::RefCell::new(None::<fs::File>);
    refuse(
        "authority-held",
        restore(&out.join("py.age"), &py_sha),
        &|| {
            let f = fs::OpenOptions::new()
                .read(true)
                .write(true)
                .open(&fence)
                .unwrap();
            // SAFETY: a valid descriptor; the lock is released when the file closes.
            let rc = unsafe { libc::flock(f.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
            assert_eq!(rc, 0);
            *held.borrow_mut() = Some(f);
        },
        "WRITER_BUSY",
    );
    held.borrow_mut().take();
    refuse(
        "authority-offline",
        restore(&out.join("py.age"), &py_sha),
        &|| fs::remove_file(&fence).unwrap(),
        "WRITER_AUTHORITY_OFFLINE",
    );
    refuse(
        "fence-moved",
        restore(&out.join("py.age"), &py_sha),
        &|| fs::write(&fence, "0".repeat(64)).unwrap(),
        "STALE_BACKUP",
    );
    refuse(
        "not-fresh",
        restore(&out.join("py.age"), &py_sha),
        &|| copy(&busy, &twins.target_live),
        "FRESH_INSTANCE_REQUIRED",
    );
    let checked = |audit: Value| {
        let mut q = restore(&out.join("py.age"), &py_sha);
        q["op"] = json!("restore.checked");
        if !audit.is_null() {
            q["args"]["snapshot_audit"] = audit;
        }
        q
    };
    refuse(
        "archived-request-id",
        {
            let mut q = restore(&out.join("py.age"), &py_sha);
            q["request"] = json!("prior-1");
            q
        },
        &|| {},
        "REQUEST_ID_IN_ARCHIVE",
    );
    refuse(
        "checked-missing",
        checked(Value::Null),
        &|| {},
        "INVALID_SNAPSHOT_AUDIT",
    );
    let boundary = py_backup["result"]["snapshot_audit"].clone();
    let mut wrong = boundary.clone();
    wrong["count"] = json!(wrong["count"].as_u64().unwrap() + 1);
    refuse(
        "checked-wrong",
        checked(wrong),
        &|| {},
        "SNAPSHOT_AUDIT_MISMATCH",
    );
    let ok = twins.compare("checked", &checked(boundary), || {});
    assert_eq!(ok["ok"], json!(true), "{ok}");

    // Crafted archives: valid encryption, edited contents.
    let crafted = |name: &str, meta: &str, member: &str| {
        let file = craft(&py_tar, &scratch, name, meta, member, &k.recipient[0]);
        let digest = file_sha(&file);
        restore(&file, &digest)
    };
    let inside = format!(
        "meta['authority'] = {:?}",
        twins
            .target_home()
            .join("writer.json")
            .display()
            .to_string()
    );
    let cases: [(&str, &str, &str, &str); 16] = [
        (
            "instance",
            "meta['instance'] = '0' * 32",
            "",
            "INSTANCE_MISMATCH",
        ),
        ("schema", "meta['schema'] = 99", "", "INCOMPATIBLE"),
        ("schema-text", "meta['schema'] = '2'", "", "INCOMPATIBLE"),
        // Archive format 6: the schema must be an int, not merely equal to one.
        (
            "schema-float",
            "meta['schema'] = float(meta['schema'])",
            "",
            "INCOMPATIBLE",
        ),
        ("schema-bool", "meta['schema'] = True", "", "INCOMPATIBLE"),
        // Below reader 5 an archive holds no delivery lanes (lanes.check_restore).
        (
            "lane-below-5",
            "",
            "if m.name.endswith('state.db'):\n    import os, sqlite3, tempfile\n    \
             f = tempfile.NamedTemporaryFile(delete=False)\n    f.write(data)\n    f.close()\n    \
             con = sqlite3.connect(f.name)\n    \
             con.execute(\"insert into records values ('lane', 'x', '{}')\")\n    \
             con.commit()\n    con.close()\n    data = open(f.name, 'rb').read()\n    os.unlink(f.name)",
            "INCOMPATIBLE",
        ),
        (
            "fence-length",
            "meta['fence'] = 'short'",
            "",
            "INVALID_BACKUP",
        ),
        ("authority-inside", &inside, "", "UNSAFE_AUTHORITY"),
        (
            "authority-missing",
            "meta['authority'] = '/nonexistent/.mw-fences/' + 'a' * 32",
            "",
            "WRITER_AUTHORITY_OFFLINE",
        ),
        ("no-instance", "del meta['instance']", "", "invalid_input"),
        (
            "escape",
            "",
            "if m.name.startswith('artifacts/'):\n    m.name = 'artifacts/../escape'",
            "INVALID_BACKUP",
        ),
        (
            "foreign-member",
            "",
            "if m.name.startswith('artifacts/'):\n    m.name = 'other/file'",
            "INVALID_BACKUP",
        ),
        (
            "symlink-member",
            "",
            "if m.name.startswith('artifacts/'):\n    m.type = tarfile.SYMTYPE\n    m.linkname = '/etc/passwd'\n    data = b''",
            "INVALID_BACKUP",
        ),
        (
            "directory-member",
            "",
            "if m.name.startswith('artifacts/'):\n    m.type = tarfile.DIRTYPE\n    data = b''",
            "INVALID_BACKUP",
        ),
        (
            "drift",
            "meta['workspaces'] = {k: '0' * 64 for k in meta['workspaces']}",
            "",
            "WORKSPACE_DRIFT",
        ),
        (
            "no-manifest",
            "",
            "if m.name == 'restore.json':\n    m.name = 'artifacts/manifest'",
            "operation_failed",
        ),
    ];
    for (label, meta, member, reason) in cases {
        refuse(label, crafted(label, meta, member), &|| {}, reason);
    }
    // A reader 5 archive (format 6) carries delivery lanes: Rust declines it before any effect,
    // so Python answers. This one has no lane state, which Python refuses.
    let reader5 = crafted(
        "reader-5",
        "meta['schema'] = 6",
        "if m.name.endswith('state.db'):\n    import os, sqlite3, tempfile\n    \
         f = tempfile.NamedTemporaryFile(delete=False)\n    f.write(data)\n    f.close()\n    \
         con = sqlite3.connect(f.name)\n    con.execute('pragma user_version=5')\n    \
         con.commit()\n    con.close()\n    data = open(f.name, 'rb').read()\n    os.unlink(f.name)",
    );
    twins.reset();
    let untouched = twins.state();
    assert!(
        mw_engine::dispatch(&reader5, &root(), &twins.target_home(), false).is_err(),
        "Rust declines a reader 5 archive"
    );
    same(
        &twins.state(),
        &untouched,
        "reader-5: nothing changed before the fallback",
    );
    let restored = python(&twins.target_home(), &reader5, "restore");
    assert_eq!(
        restored["reason"],
        json!("INCOMPATIBLE"),
        "Python refuses it: {restored}"
    );

    // ---- Offboard: the same idle home retired by each side.
    let idle_live = scratch.join("idle");
    let idle_home = source(&idle_live, false);
    // Retirement with retention refuses operator files outside the exported directories.
    fs::remove_file(idle_home.join("logs/extra.log")).unwrap();
    let idle_saved = scratch.join("idle.saved");
    copy(&idle_live, &idle_saved);
    let instance = {
        let w: Value =
            serde_json::from_slice(&fs::read(idle_home.join("writer.json")).unwrap()).unwrap();
        let _ = w;
        let db = dump(&idle_home.join("state.db"));
        db["records"]
            .as_array()
            .unwrap()
            .iter()
            .find(|r| r[0] == "system" && r[1] == "instance")
            .map(|r| serde_json::from_str::<Value>(r[2].as_str().unwrap()).unwrap()["uuid"].clone())
            .unwrap()
    };
    for (label, extra) in [
        ("offboard", json!({})),
        (
            "offboard-retained",
            json!({"retain_until": clock() + 86400}),
        ),
        (
            "offboard-wrong-instance",
            json!({"instance": "0".repeat(32)}),
        ),
    ] {
        let q = |side: &str| {
            let mut args = json!({"instance": instance,
                                  "output": out.join(format!("{label}-{side}.age")),
                                  "recipient": k.recipient[0]});
            for (key, v) in extra.as_object().unwrap() {
                args[key] = v.clone();
            }
            json!({"op": "offboard", "schema": 1, "request": "offboard-1", "args": args})
        };
        copy(&idle_saved, &idle_live);
        let py = python(&idle_home, &q("py"), label);
        let py_state = json!({"inst": tree(&idle_live), "out": tree(&out)});
        let py_retired = scratch.join(format!("{label}-py.retired"));
        copy(&idle_live, &py_retired);
        copy(&idle_saved, &idle_live);
        let rs = rust(&idle_home, &q("rs"), label);
        let rs_state = json!({"inst": tree(&idle_live), "out": tree(&out)});
        let rs_retired = scratch.join(format!("{label}-rs.retired"));
        copy(&idle_live, &rs_retired);
        eprintln!(
            "{label}: {} {}",
            py["reason"],
            py.get("message").cloned().unwrap_or(Value::Null)
        );
        if py["ok"] != json!(true) {
            same(&rs, &py, &format!("{label}: reply"));
            same(
                &rs_state["inst"],
                &py_state["inst"],
                &format!("{label}: state"),
            );
            continue;
        }
        assert_eq!(rs["ok"], json!(true), "{label}: {rs}");
        let (pys, rss) = (
            py["result"]["sha256"].as_str().unwrap().to_string(),
            rs["result"]["sha256"].as_str().unwrap().to_string(),
        );
        let side = |s: &str| (format!("{label}-{s}.age"), format!("{label}-<side>.age"));
        let pm = py["result"]["retirement"]["digest"]
            .as_str()
            .unwrap()
            .to_string();
        let rm = rs["result"]["retirement"]["digest"]
            .as_str()
            .unwrap()
            .to_string();
        let sw = vec![
            (pys.clone(), "<sha256>".to_string()),
            (rss.clone(), "<sha256>".to_string()),
            (pm, "<manifest>".to_string()),
            (rm, "<manifest>".to_string()),
            side("py"),
            side("rs"),
        ];
        let mut pyn = neutral(&py, &sw);
        let mut rsn = neutral(&rs, &sw);
        for r in [&mut pyn, &mut rsn] {
            r["result"].as_object_mut().unwrap().remove("bytes");
        }
        same(&rsn, &pyn, &format!("{label}: reply"));
        let mask = |s: &Value| {
            let mut s = neutral(s, &sw);
            let db = &mut s["inst"]["home/state.db"]["db"];
            unchain(db);
            for row in db["requests"].as_array_mut().unwrap() {
                row[2] = json!("<reply>");
            }
            // Each archive's own files: compare their names, not their bytes.
            let out = s["out"].as_object_mut().unwrap();
            let keys: Vec<String> = out.keys().cloned().collect();
            let mut kept = serde_json::Map::new();
            for key in keys {
                if key.contains(label) {
                    let v = out.remove(&key).unwrap();
                    let shown = if key.ends_with(".age") {
                        json!(v["mode"])
                    } else {
                        v
                    };
                    kept.insert(key, shown);
                } else {
                    out.remove(&key);
                }
            }
            s["out"] = Value::Object(kept);
            s
        };
        let (pm, rm) = (mask(&py_state), mask(&rs_state));
        same(
            &rm["inst"],
            &pm["inst"],
            &format!("{label}: instance after offboard"),
        );
        same(&rm["out"], &pm["out"], &format!("{label}: exports"));
        // The pinned manifests: the home's inode and the inventory's (device, inode) pairs are
        // each copy's own; the file digests must agree except the SQLite file's.
        let manifest = |side: &str| {
            let path = out.join(format!("{label}-{side}.age.retirement.json"));
            let mut m: Value = serde_json::from_slice(&fs::read(path).unwrap()).unwrap();
            let m = m.as_object_mut().unwrap();
            m.remove("root");
            let tree = m.remove("tree");
            let mut m = neutral(&Value::Object(m.clone()), &sw);
            m["tree"] = match tree {
                Some(Value::Object(t)) => Value::Object(
                    t.into_iter()
                        .map(|(k, v)| (k, v.as_array().unwrap().last().unwrap().clone()))
                        .collect(),
                ),
                other => other.unwrap_or(Value::Null),
            };
            m
        };
        let (mut pyt, mut rst) = (manifest("py"), manifest("rs"));
        let (ptree, rtree) = (pyt["tree"].take(), rst["tree"].take());
        same(&rst, &pyt, &format!("{label}: retirement manifest"));
        if let (Value::Object(p), Value::Object(r)) = (&ptree, &rtree) {
            assert_eq!(
                p.keys().collect::<Vec<_>>(),
                r.keys().collect::<Vec<_>>(),
                "{label}: inventory"
            );
            let differ = p.iter().filter(|(k, v)| r[k.as_str()] != **v).count();
            assert!(differ <= 1, "{label}: {differ} inventory digests differ");
            eprintln!(
                "{label}: inventory of {} entries, {differ} differing (state.db)",
                p.len()
            );
        } else {
            assert_eq!(rtree, ptree);
        }
        // A successor restores each retired export, taking custody of the fence.
        for (side, retired, digest) in [("py", &py_retired, &pys), ("rs", &rs_retired, &rss)] {
            let successor = Twins {
                saved: retired.clone(),
                live: idle_live.clone(),
                target_saved: twins.target_saved.clone(),
                target_live: twins.target_live.clone(),
            };
            let file = out.join(format!("{label}-{side}.age"));
            let r = successor.compare(
                &format!("{label}-{side}-successor"),
                &restore(&file, digest),
                || {},
            );
            assert_eq!(r["ok"], json!(true), "{r}");
        }
    }
}
