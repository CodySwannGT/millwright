//! Port of `engine/preview.py`: one GET-only disposable preview. The token is exchanged for a
//! short-lived host cookie. Python runs it as its own process (`agents.py`, op `preview`); here it is
//! `main`, for the binary to run the same way once `preview` is served by Rust.
//!
//! The HTTP layer reproduces what `http.server.BaseHTTPRequestHandler` sends for this handler: an
//! HTTP/1.0 status line, `Server` and `Date` headers, its error page and one request per connection.
//! The `Server` header names this implementation instead of a Python version. Where Python's
//! handler raises, the connection closes without a response, as it does in Python.

use mw_store::{Error, Open, Store, uid};
use serde_json::Value;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

const SERVER: &str = "BaseHTTP/0.6 millwright";

/// `http.server.DEFAULT_ERROR_MESSAGE` of Python 3.14.
const ERROR_PAGE: &str = "<!DOCTYPE HTML>\n<html lang=\"en\">\n    <head>\n        <meta charset=\"utf-8\">\n        <style type=\"text/css\">\n            :root {\n                color-scheme: light dark;\n            }\n        </style>\n        <title>Error response</title>\n    </head>\n    <body>\n        <h1>Error response</h1>\n        <p>Error code: {code}</p>\n        <p>Message: {message}.</p>\n        <p>Error code explanation: {code} - {explain}.</p>\n    </body>\n</html>\n";

/// `BaseHTTPRequestHandler.responses` (Python 3.14): the short and long text of each status.
fn reason(code: i64) -> (&'static str, &'static str) {
    match code {
        100 => ("Continue", "Request received, please continue"),
        101 => (
            "Switching Protocols",
            "Switching to new protocol; obey Upgrade header",
        ),
        102 => ("Processing", "Server is processing the request"),
        103 => ("Early Hints", "Headers sent to prepare for the response"),
        200 => ("OK", "Request fulfilled, document follows"),
        201 => ("Created", "Document created, URL follows"),
        202 => (
            "Accepted",
            "Request accepted, processing continues off-line",
        ),
        203 => (
            "Non-Authoritative Information",
            "Request fulfilled from cache",
        ),
        204 => ("No Content", "Request fulfilled, nothing follows"),
        205 => ("Reset Content", "Clear input form for further input"),
        206 => ("Partial Content", "Partial content follows"),
        207 => (
            "Multi-Status",
            "Response contains multiple statuses in the body",
        ),
        208 => ("Already Reported", "Operation has already been reported"),
        226 => ("IM Used", "Request completed using instance manipulations"),
        300 => (
            "Multiple Choices",
            "Object has several resources -- see URI list",
        ),
        301 => (
            "Moved Permanently",
            "Object moved permanently -- see URI list",
        ),
        302 => ("Found", "Object moved temporarily -- see URI list"),
        303 => ("See Other", "Object moved -- see Method and URL list"),
        304 => ("Not Modified", "Document has not changed since given time"),
        305 => (
            "Use Proxy",
            "You must use proxy specified in Location to access this resource",
        ),
        307 => (
            "Temporary Redirect",
            "Object moved temporarily -- see URI list",
        ),
        308 => (
            "Permanent Redirect",
            "Object moved permanently -- see URI list",
        ),
        400 => ("Bad Request", "Bad request syntax or unsupported method"),
        401 => ("Unauthorized", "No permission -- see authorization schemes"),
        402 => ("Payment Required", "No payment -- see charging schemes"),
        403 => (
            "Forbidden",
            "Request forbidden -- authorization will not help",
        ),
        404 => ("Not Found", "Nothing matches the given URI"),
        405 => (
            "Method Not Allowed",
            "Specified method is invalid for this resource",
        ),
        406 => ("Not Acceptable", "URI not available in preferred format"),
        407 => (
            "Proxy Authentication Required",
            "You must authenticate with this proxy before proceeding",
        ),
        408 => ("Request Timeout", "Request timed out; try again later"),
        409 => ("Conflict", "Request conflict"),
        410 => (
            "Gone",
            "URI no longer exists and has been permanently removed",
        ),
        411 => ("Length Required", "Client must specify Content-Length"),
        412 => ("Precondition Failed", "Precondition in headers is false"),
        413 => ("Content Too Large", "Content is too large"),
        414 => ("URI Too Long", "URI is too long"),
        415 => (
            "Unsupported Media Type",
            "Entity body in unsupported format",
        ),
        416 => ("Range Not Satisfiable", "Cannot satisfy request range"),
        417 => (
            "Expectation Failed",
            "Expect condition could not be satisfied",
        ),
        418 => (
            "I'm a Teapot",
            "Server refuses to brew coffee because it is a teapot",
        ),
        421 => (
            "Misdirected Request",
            "Server is not able to produce a response",
        ),
        422 => (
            "Unprocessable Content",
            "Server is not able to process the contained instructions",
        ),
        423 => ("Locked", "Resource of a method is locked"),
        424 => (
            "Failed Dependency",
            "Dependent action of the request failed",
        ),
        425 => (
            "Too Early",
            "Server refuses to process a request that might be replayed",
        ),
        426 => (
            "Upgrade Required",
            "Server refuses to perform the request using the current protocol",
        ),
        428 => (
            "Precondition Required",
            "The origin server requires the request to be conditional",
        ),
        429 => (
            "Too Many Requests",
            "The user has sent too many requests in a given amount of time (\"rate limiting\")",
        ),
        431 => (
            "Request Header Fields Too Large",
            "The server is unwilling to process the request because its header fields are too large",
        ),
        451 => (
            "Unavailable For Legal Reasons",
            "The server is denying access to the resource as a consequence of a legal demand",
        ),
        500 => ("Internal Server Error", "Server got itself in trouble"),
        501 => ("Not Implemented", "Server does not support this operation"),
        502 => ("Bad Gateway", "Invalid responses from another server/proxy"),
        503 => (
            "Service Unavailable",
            "The server cannot process the request due to a high load",
        ),
        504 => (
            "Gateway Timeout",
            "The gateway server did not receive a timely response",
        ),
        505 => ("HTTP Version Not Supported", "Cannot fulfill request"),
        506 => (
            "Variant Also Negotiates",
            "Server has an internal configuration error",
        ),
        507 => (
            "Insufficient Storage",
            "Server is not able to store the representation",
        ),
        508 => (
            "Loop Detected",
            "Server encountered an infinite loop while processing a request",
        ),
        510 => (
            "Not Extended",
            "Request does not meet the resource access policy",
        ),
        511 => (
            "Network Authentication Required",
            "The client needs to authenticate to gain network access",
        ),
        _ => ("", ""),
    }
}

fn time_now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// `email.utils.formatdate(time.time(), usegmt=True)`.
fn http_date(t: f64) -> String {
    let secs = t.floor() as i64;
    let days = secs.div_euclid(86400);
    let rem = secs.rem_euclid(86400);
    let (h, m, s) = (rem / 3600, rem % 3600 / 60, rem % 60);
    // Civil date from days since 1970-01-01 (Howard Hinnant's algorithm).
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    let weekday = ["Thu", "Fri", "Sat", "Sun", "Mon", "Tue", "Wed"][days.rem_euclid(7) as usize];
    let names = [
        "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ];
    format!(
        "{weekday}, {d:02} {} {year:04} {h:02}:{m:02}:{s:02} GMT",
        names[(month - 1) as usize]
    )
}

/// `html.escape(text, quote=False)`.
fn escape(text: &str) -> String {
    text.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
}

/// Python's `repr()` of a str, for the messages `parse_request` formats with `%r`.
fn repr(s: &str) -> String {
    crate::py::repr(&Value::String(s.to_string()))
}

/// Whether Python's handler catches this error as `(Error, sqlite3.Error, OSError)`.
fn caught(e: &Error) -> bool {
    if e.code == mw_store::FALLBACK {
        return false;
    }
    match e.exception.as_deref() {
        None => true,
        Some(name) => matches!(
            name,
            "ProgrammingError"
                | "OperationalError"
                | "IntegrityError"
                | "DatabaseError"
                | "InterfaceError"
                | "OSError"
                | "FileNotFoundError"
                | "PermissionError"
                | "BlockingIOError"
        ),
    }
}

/// One parsed request, as `BaseHTTPRequestHandler` holds it.
pub struct Request {
    pub version: String,
    pub command: String,
    pub path: String,
    /// Header lines in order, names as sent; `None` for HTTP/0.9.
    pub headers: Vec<(String, String)>,
}

impl Request {
    /// `self.headers.get(name)`: the first header of that name, ignoring case.
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(k, _)| k.eq_ignore_ascii_case(name))
            .map(|(_, v)| v.as_str())
    }
}

/// What the handler sends: a status, extra headers and a body, or nothing (the handler raised).
#[derive(Debug, PartialEq, Eq)]
pub enum Reply {
    Response {
        code: i64,
        headers: Vec<(String, String)>,
        body: Vec<u8>,
    },
    Error {
        code: i64,
        message: Option<String>,
    },
    Nothing,
}

/// The preview's arguments: `env, generation, expires, grant = sys.argv[1:]` and the token.
pub struct Preview {
    pub env: String,
    pub generation: String,
    pub expires: i64,
    pub grant: String,
    pub token: String,
    pub root: PathBuf,
    pub port: u16,
}

impl Preview {
    /// `Handler.do_GET`.
    pub fn get(&self, q: &Request) -> Reply {
        let host = format!("127.0.0.1:{}", self.port);
        if time_now() >= self.expires as f64 || q.header("Host") != Some(host.as_str()) {
            return Reply::Error {
                code: 403,
                message: None,
            };
        }
        // Keep a shared writer fence through the response. A previous host cannot serve previews
        // after custody moves to its replacement.
        let Some(home) = std::env::var_os("MW_HOME") else {
            return Reply::Nothing; // KeyError in the handler.
        };
        let home = match std::fs::canonicalize(&home) {
            Ok(h) => h,
            Err(_) => PathBuf::from(home),
        };
        let e = match self.state(&home) {
            Ok(Ok(e)) => e,
            Ok(Err(reply)) => return reply,
            // `except (Error, sqlite3.Error, OSError)`; anything else escapes the handler.
            Err(e) if caught(&e) => {
                return Reply::Error {
                    code: 410,
                    message: None,
                };
            }
            Err(_) => return Reply::Nothing,
        };
        // `e["state"] != "ready" or str(e["generation"]) != generation`; a missing key raises.
        let Some(state) = e.get("state") else {
            return Reply::Nothing;
        };
        let stale = if state != "ready" {
            true
        } else {
            match e.get("generation") {
                Some(g) => crate::py::str(g) != self.generation,
                None => return Reply::Nothing,
            }
        };
        if stale {
            return Reply::Error {
                code: 410,
                message: None,
            };
        }
        if q.path == format!("/{}", self.token) {
            return Reply::Response {
                code: 303,
                headers: vec![
                    ("Location".into(), "/".into()),
                    ("Referrer-Policy".into(), "no-referrer".into()),
                    (
                        "Set-Cookie".into(),
                        format!(
                            "mw{}={}; Path=/; HttpOnly; SameSite=Strict",
                            self.env, self.token
                        ),
                    ),
                ],
                body: Vec::new(),
            };
        }
        let cookie = format!("mw{}={}", self.env, self.token);
        if !q
            .header("Cookie")
            .unwrap_or("")
            .split("; ")
            .any(|c| c == cookie)
        {
            return Reply::Error {
                code: 403,
                message: None,
            };
        }
        if !matches!(
            q.path.as_str(),
            "/" | "/index.html" | "/millwright.js" | "/health"
        ) {
            return Reply::Error {
                code: 404,
                message: None,
            };
        }
        // `res = checks.response(e["container"], self.path)`: one GET inside the container. An
        // error escapes the handler before anything is sent.
        let Some(Value::String(container)) = e.get("container") else {
            return Reply::Nothing;
        };
        let Ok(res) = super::delivery_checks::response(container, &q.path) else {
            return Reply::Nothing;
        };
        let Some(code) = res.get("status").and_then(Value::as_i64) else {
            return Reply::Nothing;
        };
        let kind = if q.path.ends_with(".js") {
            "application/javascript"
        } else {
            "text/html"
        };
        // The headers are sent before the content is decoded; a bad body ends the response there.
        let body = match res.get("content") {
            Some(Value::String(content)) => {
                super::delivery_checks::b64decode(content).unwrap_or_default()
            }
            _ => Vec::new(),
        };
        Reply::Response {
            code,
            headers: vec![
                ("Cache-Control".into(), "no-store".into()),
                (
                    "Content-Security-Policy".into(),
                    "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'".into(),
                ),
                ("Content-Type".into(), kind.into()),
            ],
            body,
        }
    }

    /// The environment record under a fresh request, or the reply for a refused grant. `Err` for
    /// what Python's handler maps to 410 (core.Error, sqlite3.Error, OSError).
    fn state(&self, home: &Path) -> Result<Result<serde_json::Map<String, Value>, Reply>, Error> {
        let c = match Store::open(home, &self.root, &uid(), false) {
            Open::Ready(c) => c,
            Open::Failed(e) => return Err(e),
            // A home only Python opens: the request is not served here.
            Open::Python(why) => return Err(Error::new(mw_store::FALLBACK, why)),
        };
        let result = (|| {
            if !self.grant.is_empty() {
                let g = c.need("access", &self.grant)?;
                let attempt = match g.get("attempt") {
                    Some(a) => c.need_value("attempt", a)?,
                    None => return Ok(Err(Reply::Nothing)),
                };
                let worker = match attempt.get("worker") {
                    Some(w) => c.need_value("worker", w)?,
                    None => return Ok(Err(Reply::Nothing)),
                };
                // `not g["enabled"] or g["expires"] <= time.time() or not worker["enabled"]
                // or g["generation"] != worker["generation"]`, evaluated in order.
                let refused = || -> Option<bool> {
                    if !crate::py::truthy(g.get("enabled")?) {
                        return Some(true);
                    }
                    let expires = crate::py::Num::of(g.get("expires")?).ok()?.float();
                    if expires <= time_now() {
                        return Some(true);
                    }
                    if !crate::py::truthy(worker.get("enabled")?) {
                        return Some(true);
                    }
                    Some(!crate::py::eq(
                        g.get("generation")?,
                        worker.get("generation")?,
                    ))
                };
                match refused() {
                    None => return Ok(Err(Reply::Nothing)),
                    Some(true) => {
                        return Ok(Err(Reply::Error {
                            code: 403,
                            message: None,
                        }));
                    }
                    Some(false) => {}
                }
            }
            let e = c.need("environment", &self.env)?;
            Ok(Ok(e.as_object().cloned().unwrap_or_default()))
        })();
        c.rollback();
        result
    }
}

/// `BaseHTTPRequestHandler.handle_one_request` and `parse_request`, then the handler.
fn handle(preview: &Preview, stream: TcpStream) {
    let mut reader = BufReader::new(match stream.try_clone() {
        Ok(s) => s,
        Err(_) => return,
    });
    let mut out = stream;
    let mut line = Vec::new();
    if reader
        .by_ref()
        .take(65537)
        .read_until(b'\n', &mut line)
        .is_err()
    {
        return;
    }
    let mut q = Request {
        version: "HTTP/0.9".into(),
        command: String::new(),
        path: String::new(),
        headers: Vec::new(),
    };
    if line.len() > 65536 {
        q.version = String::new();
        return send(
            &mut out,
            &q,
            Reply::Error {
                code: 414,
                message: None,
            },
        );
    }
    if line.is_empty() {
        return;
    }
    let text: String = line.iter().map(|&b| b as char).collect();
    let text = text.trim_end_matches(['\r', '\n']);
    let words: Vec<&str> = text.split_whitespace().collect();
    if words.is_empty() {
        return;
    }
    if words.len() >= 3 {
        let version = words[words.len() - 1];
        let numbers: Option<Vec<&str>> = version
            .strip_prefix("HTTP/")
            .map(|v| v.split('.').collect());
        let valid = numbers.as_ref().is_some_and(|n| {
            n.len() == 2
                && n.iter().all(|c| {
                    !c.is_empty() && c.chars().all(|ch| ch.is_ascii_digit()) && c.len() <= 10
                })
        });
        if !valid {
            return send(
                &mut out,
                &q,
                Reply::Error {
                    code: 400,
                    message: Some(format!("Bad request version ({})", repr(version))),
                },
            );
        }
        let n = numbers.unwrap_or_default();
        let major: u64 = n[0].parse().unwrap_or(0);
        if major >= 2 {
            return send(
                &mut out,
                &q,
                Reply::Error {
                    code: 505,
                    message: Some(format!("Invalid HTTP version ({})", &version[5..])),
                },
            );
        }
        q.version = version.to_string();
    }
    if !(2..=3).contains(&words.len()) {
        return send(
            &mut out,
            &q,
            Reply::Error {
                code: 400,
                message: Some(format!("Bad request syntax ({})", repr(text))),
            },
        );
    }
    let (command, path) = (words[0], words[1]);
    if words.len() == 2 && command != "GET" {
        return send(
            &mut out,
            &q,
            Reply::Error {
                code: 400,
                message: Some(format!("Bad HTTP/0.9 request type ({})", repr(command))),
            },
        );
    }
    q.command = command.to_string();
    q.path = if path.starts_with("//") {
        format!("/{}", path.trim_start_matches('/'))
    } else {
        path.to_string()
    };
    if words.len() == 3 {
        // http.client.parse_headers: at most 100 lines of at most 65536 bytes.
        loop {
            let mut h = Vec::new();
            if reader
                .by_ref()
                .take(65537)
                .read_until(b'\n', &mut h)
                .is_err()
            {
                return;
            }
            if h.len() > 65536 {
                return send(
                    &mut out,
                    &q,
                    Reply::Error {
                        code: 431,
                        message: Some("Line too long".into()),
                    },
                );
            }
            if h.is_empty() || h == b"\r\n" || h == b"\n" {
                break;
            }
            if q.headers.len() >= 100 {
                return send(
                    &mut out,
                    &q,
                    Reply::Error {
                        code: 431,
                        message: Some("Too many headers".into()),
                    },
                );
            }
            let text: String = h.iter().map(|&b| b as char).collect();
            if let Some((name, value)) = text.split_once(':') {
                let value = value
                    .trim_start_matches([' ', '\t'])
                    .trim_end_matches(['\r', '\n']);
                q.headers.push((name.to_string(), value.to_string()));
            }
        }
    }
    if q.command != "GET" {
        let message = format!("Unsupported method ({})", repr(&q.command));
        return send(
            &mut out,
            &q,
            Reply::Error {
                code: 501,
                message: Some(message),
            },
        );
    }
    let reply = preview.get(&q);
    send(&mut out, &q, reply);
}

/// `send_response`/`send_error` and `end_headers`, as `BaseHTTPRequestHandler` writes them.
fn send(out: &mut TcpStream, q: &Request, reply: Reply) {
    let (code, headers, body, explain_message) = match reply {
        Reply::Nothing => return,
        Reply::Response {
            code,
            headers,
            body,
        } => (code, headers, body, None),
        Reply::Error { code, message } => {
            let (short, long) = reason(code);
            let message = message.unwrap_or_else(|| short.to_string());
            let page = ERROR_PAGE
                .replace("{code}", &code.to_string())
                .replace("{message}", &escape(&message))
                .replace("{explain}", &escape(long));
            let body = page.into_bytes();
            let headers = vec![
                ("Connection".into(), "close".into()),
                ("Content-Type".into(), "text/html;charset=utf-8".into()),
                ("Content-Length".into(), body.len().to_string()),
            ];
            (code, headers, body, Some(message))
        }
    };
    let mut head = String::new();
    if q.version != "HTTP/0.9" {
        let phrase = explain_message.unwrap_or_else(|| reason(code).0.to_string());
        head.push_str(&format!("HTTP/1.0 {code} {phrase}\r\n"));
        head.push_str(&format!("Server: {SERVER}\r\n"));
        head.push_str(&format!("Date: {}\r\n", http_date(time_now())));
        for (k, v) in &headers {
            head.push_str(&format!("{k}: {v}\r\n"));
        }
        head.push_str("\r\n");
    }
    let mut bytes = head.into_bytes();
    if q.command != "HEAD" {
        bytes.extend_from_slice(&body);
    }
    let _ = out.write_all(&bytes);
    let _ = out.flush();
}

/// `preview.py` as a program: `args` are `env, generation, expires, grant`; `token` is the line read
/// from standard input. Prints the port, then serves until `expires`.
pub fn main(
    root: &Path,
    args: &[String],
    token: &str,
    stdout: &mut impl Write,
) -> Result<(), Error> {
    let [env, generation, expires_text, grant] = args else {
        return Err(Error::raised("ValueError"));
    };
    // Python reads `int(expires)` only in the serving loop, after printing the port.
    let expires: Option<i64> = expires_text.trim().parse().ok();
    let listener = TcpListener::bind("127.0.0.1:0").map_err(|e| crate::py::value::os_error(&e))?;
    let port = listener
        .local_addr()
        .map_err(|e| crate::py::value::os_error(&e))?
        .port();
    let preview = Preview {
        env: env.clone(),
        generation: generation.clone(),
        expires: expires.unwrap_or(0),
        grant: grant.clone(),
        token: crate::pylib::text::strip(token).to_string(),
        root: root.to_path_buf(),
        port,
    };
    writeln!(stdout, "{port}").map_err(|e| crate::py::value::os_error(&e))?;
    stdout.flush().map_err(|e| crate::py::value::os_error(&e))?;
    let Some(expires) = expires else {
        return Err(Error::raised("ValueError"));
    };
    listener
        .set_nonblocking(true)
        .map_err(|e| crate::py::value::os_error(&e))?;
    while time_now() < expires as f64 {
        // `server.timeout = 1`: wait up to a second for one connection.
        let deadline = time_now() + 1.0;
        loop {
            match listener.accept() {
                Ok((stream, _)) => {
                    let _ = stream.set_nonblocking(false);
                    handle(&preview, stream);
                    break;
                }
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    if time_now() >= deadline {
                        break;
                    }
                    std::thread::sleep(Duration::from_millis(5));
                }
                Err(_) => break,
            }
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn http_dates_match_email_utils() {
        // email.utils.formatdate(t, usegmt=True) for these instants.
        assert_eq!(http_date(0.0), "Thu, 01 Jan 1970 00:00:00 GMT");
        assert_eq!(http_date(1_767_000_000.9), "Mon, 29 Dec 2025 09:20:00 GMT");
        assert_eq!(http_date(951_782_400.0), "Tue, 29 Feb 2000 00:00:00 GMT");
    }
}
