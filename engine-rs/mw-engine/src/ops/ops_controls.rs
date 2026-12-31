//! `engine/ops_controls.py`: the migration control plane, bound either to a local registry file or
//! to a conditional HTTP authority. Helper only: `ops_lisa` reads and swaps controls through it.
//!
//! A remote authority: `Authority::build` makes the request urllib sends (method, URL, headers,
//! body, timeout), `transport` sends it with the client `ops.rs` uses for the credential broker
//! (`urllib_agent`: no proxy, no redirects, urllib's User-Agent and encoding) and reports the reply
//! in urllib's terms, and `finish` applies Python's handling of it. Header names go out in
//! lowercase, which HTTP treats as the same names. An authority URL that urllib and the Rust client
//! might read differently (`ops::simple_url`) is Python's, decided in `Authority::new` before the
//! credential is used. As for the broker, a credential holding a control character other than tab
//! is sent by Python but refused by the HTTP crate; Rust then reports the authority unavailable.

use super::ops_writer;
use crate::py;
use crate::py::json::{Loads, loads};
use mw_core::{canonical, digest};
use mw_store::{Error, FALLBACK, Store, require};
use serde_json::{Value, json};
use std::fs::File;
use std::io::Read;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::time::Duration;

pub const FIELDS: &[&str] = &[
    "writer",
    "generation",
    "checks",
    "schedules",
    "callbacks",
    "leases",
    "routes",
    "pending_releases",
];

fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

pub fn supported(state: &Value) -> bool {
    let Value::Object(m) = state else {
        return false;
    };
    let keys_ok = FIELDS.iter().all(|k| m.contains_key(*k))
        && m.keys()
            .all(|k| FIELDS.contains(&k.as_str()) || k == "plan");
    if !keys_ok {
        return false;
    }
    let generation = &m["generation"];
    if !(is_int(generation) && py::cmp(generation, &json!(0)) == Some(std::cmp::Ordering::Greater))
    {
        return false;
    }
    if !matches!(m["writer"].as_str(), Some("lisa" | "millwright" | "none")) {
        return false;
    }
    if !FIELDS
        .iter()
        .filter(|k| !matches!(**k, "writer" | "generation"))
        .all(|k| m[*k].is_array())
    {
        return false;
    }
    ["checks", "schedules"].iter().all(|k| {
        let items = m[*k].as_array().map(Vec::as_slice).unwrap_or_default();
        let strings = items
            .iter()
            .all(|v| v.as_str().is_some_and(|s| !s.is_empty()));
        if !strings {
            return false;
        }
        let mut seen: Vec<&str> = items.iter().filter_map(Value::as_str).collect();
        seen.sort_unstable();
        seen.dedup();
        seen.len() == items.len()
    })
}

pub fn initial(state: &Value) -> bool {
    supported(state)
        && state["writer"] == json!("lisa")
        && !["checks", "schedules"].iter().any(|k| {
            state[*k]
                .as_array()
                .is_some_and(|a| a.contains(&json!("millwright")))
        })
}

/// `swap(state, plan, owner)`: replace only owned entries, preserving order, gaps and all unrelated
/// controls. Returns the fenced intermediate state and the goal.
pub fn swap(state: &Value, plan: &Value, owner: &Value) -> Result<(Value, Value), Error> {
    let old = py::item(state, "writer")?.clone();
    let writer = |v: &Value| matches!(v.as_str(), Some("lisa" | "millwright"));
    require(writer(&old) && writer(owner), "INVALID_WRITER", "")?;
    let other = json!(if old == json!("millwright") {
        "lisa"
    } else {
        "millwright"
    });
    for k in ["checks", "schedules"] {
        require(
            !py::within(py::item(state, k)?, &other)?,
            "CONTROL_COLLISION",
            "",
        )?;
    }
    let generation = py::item(state, "generation")?;
    let mut base = py::merge(
        state,
        json!({"plan": plan, "generation": py::add(generation, &json!(1))?, "writer": "none"}),
    );
    let checks = py::iterate(py::item(state, "checks")?)?;
    let mut fenced = Vec::new();
    for value in &checks {
        if py::eq(value, &old) {
            fenced.push(old.clone());
            fenced.push(other.clone());
        } else {
            fenced.push(value.clone());
        }
    }
    base["checks"] = Value::Array(fenced);
    base["schedules"] = Value::Array(
        py::iterate(py::item(state, "schedules")?)?
            .into_iter()
            .filter(|v| !py::eq(v, &old))
            .collect(),
    );
    let mut goal = py::merge(
        state,
        json!({"plan": plan, "generation": py::add(generation, &json!(2))?, "writer": owner}),
    );
    for key in ["checks", "schedules"] {
        goal[key] = Value::Array(
            py::iterate(py::item(state, key)?)?
                .into_iter()
                .map(|v| if py::eq(&v, &old) { owner.clone() } else { v })
                .collect(),
        );
    }
    Ok((base, goal))
}

/// One request exactly as `Authority.request` builds it for urllib.
#[derive(Debug, Clone, PartialEq)]
pub struct Request {
    pub method: String,
    pub url: String,
    /// Header names as urllib sends them (`str.capitalize()`), in the order they were added.
    pub headers: Vec<(String, String)>,
    pub body: Option<Vec<u8>>,
    pub timeout_seconds: u64,
}

/// What the transport saw, in the terms urllib reports.
#[derive(Debug, Clone, PartialEq)]
pub enum Reply {
    /// A 2xx response: its headers (first value wins, case-insensitive) and up to 1 MiB of body.
    Ok {
        headers: Vec<(String, String)>,
        body: Vec<u8>,
    },
    /// `urllib.error.HTTPError` with this status.
    Status(u16),
    /// A redirect with a location: `NoRedirect` raises `REDIRECT_DENIED`.
    Redirect,
    /// `OSError` or `ValueError` while connecting or reading.
    Failed,
}

pub struct Authority {
    pub spec: Value,
    pub local: bool,
    pub path: PathBuf,
    pub url: Value,
    pub etag: Option<String>,
}

impl Authority {
    pub fn new(c: &Store, spec: &Value) -> Result<Self, Error> {
        let local = !spec.is_object();
        if local {
            let Value::String(path) = spec else {
                // `Path(spec)` accepts only text (or os.PathLike, which JSON cannot hold).
                return Err(Error::raised("TypeError"));
            };
            return Ok(Authority {
                spec: spec.clone(),
                local,
                path: PathBuf::from(path),
                url: Value::Null,
                etag: None,
            });
        }
        let keys: Vec<&str> = spec
            .as_object()
            .map(|m| m.keys().map(String::as_str).collect())
            .unwrap_or_default();
        require(
            keys.len() == 3
                && ["ref", "project", "endpoint"]
                    .iter()
                    .all(|k| keys.contains(k)),
            "INVALID_AUTHORITY",
            "",
        )?;
        let grant = c.need_value("grant", &spec["ref"])?;
        let url = py::get_default(&grant, "url", &Value::Null)?.clone();
        let drift = !py::truthy(&url)
            || digest(&url).map_err(|_| Error::raised("ValueError"))? != spec["endpoint"];
        require(!drift, "ENDPOINT_DRIFT", "")?;
        if !url.as_str().is_some_and(super::ops::simple_url) {
            return Err(Error::new(
                FALLBACK,
                "authority URL outside what urllib and Rust read alike",
            ));
        }
        Ok(Authority {
            spec: spec.clone(),
            local,
            path: PathBuf::new(),
            url,
            etag: None,
        })
    }

    /// `with self.lock():` the returned guard holds the lock until dropped. The file is atomically
    /// replaced, so the stable parent directory is locked, not a retired inode.
    pub fn lock(&self) -> Result<Option<File>, Error> {
        if !self.local {
            return Ok(None);
        }
        use std::os::unix::ffi::OsStrExt;
        use std::os::unix::io::FromRawFd;
        let parent = parent(&self.path);
        let name = std::ffi::CString::new(parent.as_os_str().as_bytes())
            .map_err(|_| Error::raised("ValueError"))?;
        // SAFETY: `name` is a valid C string; a returned descriptor is owned by the File below.
        #[allow(unsafe_code)]
        let fd = unsafe { libc::open(name.as_ptr(), libc::O_RDONLY | libc::O_DIRECTORY) };
        if fd < 0 {
            return Err(py::os_error(&std::io::Error::last_os_error()));
        }
        // SAFETY: `fd` is a descriptor this function just opened and nothing else owns.
        #[allow(unsafe_code)]
        let file = unsafe { File::from_raw_fd(fd) };
        use std::os::unix::io::AsRawFd;
        // SAFETY: flock on an open descriptor has no other preconditions.
        #[allow(unsafe_code)]
        let locked = unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) };
        if locked != 0 {
            return Err(py::os_error(&std::io::Error::last_os_error()));
        }
        Ok(Some(file))
    }

    /// The request `request(method, data)` sends, given the credential from `ops.secret`.
    pub fn build(&self, token: &str, method: &str, data: Option<&Value>) -> Result<Request, Error> {
        let Value::String(url) = &self.url else {
            // urllib's Request refuses a URL that is not text in ways Rust does not reproduce.
            return Err(Error::new(FALLBACK, "authority URL is not text"));
        };
        let mut headers = vec![
            ("Authorization".to_string(), format!("Bearer {token}")),
            ("Cache-control".to_string(), "no-cache".to_string()),
            ("Accept".to_string(), "application/json".to_string()),
        ];
        let mut body = None;
        if method == "PUT" {
            let etag = self.etag.as_deref().filter(|e| !e.is_empty());
            require(etag.is_some(), "FENCE_UNAVAILABLE", "")?;
            let data = data.unwrap_or(&Value::Null);
            headers.push(("If-match".into(), etag.unwrap_or_default().to_string()));
            headers.push(("Content-type".into(), "application/json".into()));
            headers.push((
                "Idempotency-key".into(),
                digest(data).map_err(|_| Error::raised("ValueError"))?,
            ));
            body = Some(
                canonical(data)
                    .map_err(|_| Error::raised("ValueError"))?
                    .into_bytes(),
            );
        }
        Ok(Request {
            method: method.to_string(),
            url: url.clone(),
            headers,
            body,
            timeout_seconds: 12,
        })
    }

    /// Python's handling of what urllib returned for `method`.
    pub fn finish(&mut self, method: &str, reply: Reply) -> Result<Value, Error> {
        match reply {
            Reply::Status(code) => Err(Error::new(
                if matches!(code, 409 | 412) {
                    "WRITER_DRIFT"
                } else {
                    "AUTHORITY_UNAVAILABLE"
                },
                "",
            )),
            Reply::Redirect => Err(Error::new("REDIRECT_DENIED", "")),
            Reply::Failed => Err(Error::new("AUTHORITY_UNAVAILABLE", "")),
            Reply::Ok { headers, body } => {
                if method != "GET" {
                    return Ok(Value::Null);
                }
                let header = |name: &str| {
                    headers
                        .iter()
                        .find(|(k, _)| k.eq_ignore_ascii_case(name))
                        .map(|(_, v)| v.clone())
                };
                self.etag = header("ETag");
                let fenced = self
                    .etag
                    .as_deref()
                    .is_some_and(|e| !e.is_empty() && e.starts_with('"') && e.ends_with('"'))
                    && header("Millwright-Fence").as_deref() == Some("generation");
                require(fenced, "FENCE_UNAVAILABLE", "")?;
                let body = &body[..body.len().min(1024 * 1024)];
                match loads(body) {
                    Ok(v) => Ok(v),
                    Err(Loads::Invalid(_)) => Err(Error::new("AUTHORITY_UNAVAILABLE", "")),
                    Err(Loads::Unrepresentable) => {
                        Err(Error::new(FALLBACK, "authority reply outside Rust's range"))
                    }
                }
            }
        }
    }

    pub fn request(
        &mut self,
        c: &mut Store,
        method: &str,
        data: Option<&Value>,
    ) -> Result<Value, Error> {
        let token = ops_secret(
            c,
            &self.spec["ref"],
            "migration.control",
            &self.spec["project"],
        )?;
        let request = self.build(&token, method, data)?;
        let reply = transport(&request)?;
        self.finish(method, reply)
    }

    pub fn read(&mut self, c: &mut Store) -> Result<Value, Error> {
        if !self.local {
            return self.request(c, "GET", None);
        }
        let Ok(s) = self.path.symlink_metadata() else {
            return Ok(json!({}));
        };
        let is_file = std::fs::metadata(&self.path).is_ok_and(|m| m.is_file());
        if is_file && !s.file_type().is_symlink() && s.nlink() == 1 && s.len() < 1024 * 1024 {
            let Ok(bytes) = std::fs::read(&self.path) else {
                return Ok(json!({}));
            };
            return match loads(&bytes) {
                Ok(v) => Ok(v),
                Err(Loads::Invalid(_)) => Ok(json!({})),
                Err(Loads::Unrepresentable) => {
                    Err(Error::new(FALLBACK, "control file outside Rust's range"))
                }
            };
        }
        Ok(json!({}))
    }

    pub fn change(&mut self, c: &mut Store, expected: &Value, target: &Value) -> Result<(), Error> {
        let current = supported(expected) && supported(target) && {
            let read = self.read(c)?;
            py::eq(&read, expected)
        };
        require(current, "WRITER_DRIFT", "")?;
        if self.local {
            let text = canonical(target).map_err(|_| Error::raised("ValueError"))?;
            ops_writer::write(&self.path, text.as_bytes(), false)?;
        } else {
            self.request(c, "PUT", Some(target))?;
        }
        let read = self.read(c)?;
        require(py::eq(&read, target), "READBACK_FAILED", "")
    }
}

/// `Path(spec).parent`: `.` for a bare name.
fn parent(path: &Path) -> PathBuf {
    match path.parent() {
        Some(p) if !p.as_os_str().is_empty() => p.to_path_buf(),
        None if path.has_root() => path.to_path_buf(),
        _ => PathBuf::from("."),
    }
}

/// `ops.secret(c, ref, action, project)`.
fn ops_secret(
    c: &mut Store,
    reference: &Value,
    action: &str,
    project: &Value,
) -> Result<String, Error> {
    super::ops::secret(c, reference, &json!(action), project, &Value::Null, false)
}

/// urllib's `build_opener(NoRedirect, ProxyHandler({})).open(req, timeout=12)`, reported as
/// `Authority.request` sees it.
pub fn transport(request: &Request) -> Result<Reply, Error> {
    let agent = super::ops::urllib_agent(Duration::from_secs(request.timeout_seconds));
    let mut builder = ureq::http::Request::builder()
        .method(request.method.as_str())
        .uri(request.url.as_str());
    for (name, value) in &request.headers {
        // Err: http.client raises ValueError, or Python sends what the HTTP crate refuses.
        let Ok(value) = super::ops::latin1_header(value) else {
            return Ok(Reply::Failed);
        };
        builder = builder.header(name.as_str(), value);
    }
    builder = builder.header("Connection", "close");
    let sent = match &request.body {
        Some(body) => builder.body(body.clone()).map(|r| agent.run(r)),
        None => builder.body(()).map(|r| agent.run(r)),
    };
    let Ok(Ok(mut response)) = sent else {
        return Ok(Reply::Failed);
    };
    // http.client reads header values as Latin-1.
    let latin1 = |v: &ureq::http::HeaderValue| -> String {
        v.as_bytes().iter().map(|&b| char::from(b)).collect()
    };
    let status = response.status().as_u16();
    if !(200..300).contains(&status) {
        if matches!(status, 301 | 302 | 303 | 307 | 308) {
            let headers = response.headers();
            if let Some(location) = headers.get("location").or_else(|| headers.get("uri")) {
                // `http_error_302`: a followable scheme reaches `NoRedirect`; another is an
                // HTTPError with this status; a malformed location is urlsplit's ValueError.
                return Ok(match super::ops::redirect_allowed(&latin1(location)) {
                    Ok(true) => Reply::Redirect,
                    Ok(false) => Reply::Status(status),
                    Err(_) => Reply::Failed,
                });
            }
        }
        return Ok(Reply::Status(status));
    }
    let headers = response
        .headers()
        .iter()
        .map(|(k, v)| (k.as_str().to_string(), latin1(v)))
        .collect();
    let mut body = Vec::new();
    if request.method == "GET" {
        let read = response
            .body_mut()
            .with_config()
            .limit(u64::MAX)
            .reader()
            .take(1024 * 1024)
            .read_to_end(&mut body);
        if read.is_err() {
            // Python reads the body only after the fence headers pass, and then a failed read
            // is AUTHORITY_UNAVAILABLE: an empty body gives `finish` that same order and answer.
            body.clear();
        }
    }
    Ok(Reply::Ok { headers, body })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;
    use std::net::TcpListener;

    /// One HTTP exchange on 127.0.0.1: the URL to call, and the raw request the server read.
    fn serve(reply: &'static [u8]) -> (String, std::thread::JoinHandle<Vec<u8>>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!(
            "http://127.0.0.1:{}/control",
            listener.local_addr().unwrap().port()
        );
        let handle = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut seen = Vec::new();
            let mut buf = [0u8; 4096];
            loop {
                let n = stream.read(&mut buf).unwrap();
                seen.extend_from_slice(&buf[..n]);
                let text = String::from_utf8_lossy(&seen).to_lowercase();
                if let Some(end) = text.find("\r\n\r\n") {
                    let length = text
                        .lines()
                        .find_map(|l| l.strip_prefix("content-length:"))
                        .map_or(0, |v| v.trim().parse::<usize>().unwrap());
                    if seen.len() >= end + 4 + length {
                        break;
                    }
                }
                if n == 0 {
                    break;
                }
            }
            stream.write_all(reply).unwrap();
            seen
        });
        (url, handle)
    }

    fn request(url: &str, method: &str, body: Option<&[u8]>) -> Request {
        Request {
            method: method.into(),
            url: url.into(),
            headers: vec![
                ("Authorization".into(), "Bearer t0ken".into()),
                ("Cache-control".into(), "no-cache".into()),
                ("Accept".into(), "application/json".into()),
            ],
            body: body.map(<[u8]>::to_vec),
            timeout_seconds: 12,
        }
    }

    #[test]
    fn get_returns_headers_and_body() {
        let (url, server) = serve(
            b"HTTP/1.1 200 OK\r\nETag: \"g1\"\r\nMillwright-Fence: generation\r\nContent-Length: 7\r\n\r\n{\"a\":1}",
        );
        let reply = transport(&request(&url, "GET", None)).unwrap();
        let sent = String::from_utf8(server.join().unwrap())
            .unwrap()
            .to_lowercase();
        assert!(sent.starts_with("get /control http/1.1\r\n"), "{sent}");
        for header in [
            "authorization: bearer t0ken",
            "cache-control: no-cache",
            "accept: application/json",
            "accept-encoding: identity",
            "user-agent: python-urllib/3.14",
            "connection: close",
        ] {
            assert!(sent.contains(header), "{header} in {sent}");
        }
        let Reply::Ok { headers, body } = reply else {
            panic!("{reply:?}");
        };
        assert_eq!(body, b"{\"a\":1}");
        assert!(headers.iter().any(|(k, v)| k == "etag" && v == "\"g1\""));
        let mut authority = Authority {
            spec: json!({}),
            local: false,
            path: PathBuf::new(),
            url: json!(url),
            etag: None,
        };
        let state = authority
            .finish("GET", Reply::Ok { headers, body })
            .unwrap();
        assert_eq!(state, json!({"a": 1}));
        assert_eq!(authority.etag.as_deref(), Some("\"g1\""));
    }

    #[test]
    fn put_sends_the_body_and_ignores_the_reply_body() {
        let (url, server) = serve(b"HTTP/1.1 204 No Content\r\n\r\n");
        let mut q = request(&url, "PUT", Some(b"{\"b\":2}"));
        q.headers.push(("If-match".into(), "\"g1\"".into()));
        let reply = transport(&q).unwrap();
        let sent = String::from_utf8(server.join().unwrap()).unwrap();
        assert!(sent.starts_with("PUT /control HTTP/1.1\r\n"), "{sent}");
        assert!(sent.to_lowercase().contains("content-length: 7"), "{sent}");
        assert!(sent.ends_with("\r\n\r\n{\"b\":2}"), "{sent}");
        assert_eq!(
            reply,
            Reply::Ok {
                headers: vec![],
                body: vec![]
            }
        );
    }

    #[test]
    fn statuses_redirects_and_failures_in_urllib_terms() {
        let cases: [(&'static [u8], Reply); 4] = [
            (b"HTTP/1.1 412 Precondition Failed\r\nContent-Length: 0\r\n\r\n", Reply::Status(412)),
            (
                b"HTTP/1.1 302 Found\r\nLocation: https://elsewhere.example/x\r\nContent-Length: 0\r\n\r\n",
                Reply::Redirect,
            ),
            (
                b"HTTP/1.1 302 Found\r\nLocation: javascript:alert(1)\r\nContent-Length: 0\r\n\r\n",
                Reply::Status(302),
            ),
            (b"HTTP/1.1 302 Found\r\nContent-Length: 0\r\n\r\n", Reply::Status(302)),
        ];
        for (raw, want) in cases {
            let (url, server) = serve(raw);
            assert_eq!(transport(&request(&url, "GET", None)).unwrap(), want);
            server.join().unwrap();
        }
        // Nothing listening: urllib's URLError, an OSError.
        let closed = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://127.0.0.1:{}/", closed.local_addr().unwrap().port());
        drop(closed);
        assert_eq!(
            transport(&request(&url, "GET", None)).unwrap(),
            Reply::Failed
        );
        // A header http.client refuses (ValueError) is never sent.
        let mut q = request(&url, "GET", None);
        q.headers[0].1 = "Bearer a\r\nX-Injected: 1".into();
        assert_eq!(transport(&q).unwrap(), Reply::Failed);
    }
}
