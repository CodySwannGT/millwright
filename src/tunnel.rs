//! Laptop loopback adapter for `millwright --host ALIAS preview`. One ephemeral web service, never
//! an unrestricted forward. Ported from `engine/ops_tunnel.py`; the HTTP handling follows Python
//! 3.14 `http.server` (status lines, error pages, request-line and header parsing).
use serde_json::Value;
use std::{
    env, fs,
    io::{self, BufRead, BufReader, IsTerminal, Read, Write},
    net::{Shutdown, TcpListener, TcpStream},
    os::unix::process::CommandExt,
    process::{Child, Command, Stdio},
    sync::{Arc, mpsc},
    thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

/// Internal subcommand that runs the loopback service. Undocumented; only `start` invokes it.
pub const SERVE: &str = "__preview-serve";
const PATHS: [&str; 4] = ["/", "/index.html", "/millwright.js", "/health"];
const INVALID: &str = "invalid host preview reply";

fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0.0, |d| d.as_secs_f64())
}

/// `http://127[.]0[.]0[.]1:([0-9]{1,5})/([a-f0-9]{32})`, a port in 1024..=65535 and
/// `now < expires <= now + 905`.
pub fn destination(answer: &Value, now: f64) -> Result<(u16, String), String> {
    let parts = answer["url"].as_str().and_then(|url| {
        let (port, token) = url.strip_prefix("http://127.0.0.1:")?.split_once('/')?;
        let digits = (1..=5).contains(&port.len()) && port.bytes().all(|b| b.is_ascii_digit());
        let hex = token.len() == 32
            && token
                .bytes()
                .all(|b| matches!(b, b'a'..=b'f' | b'0'..=b'9'));
        (digits && hex).then(|| (port.parse::<u32>().unwrap(), token.to_owned()))
    });
    match (parts, answer["expires"].as_f64()) {
        (Some((port @ 1024..=65535, token)), Some(e)) if now < e && e <= now + 905.0 => {
            Ok((port as u16, token))
        }
        _ => Err(INVALID.into()),
    }
}

/// `[a-zA-Z0-9_.@][a-zA-Z0-9_.@-]*`
pub fn valid_alias(alias: &str) -> bool {
    let ok = |c: char| c.is_ascii_alphanumeric() || "_.@".contains(c);
    alias.chars().next().is_some_and(ok) && alias.chars().all(|c| ok(c) || c == '-')
}

fn strip_ci<'a>(s: &'a [u8], prefix: &[u8]) -> Option<&'a [u8]> {
    (s.len() >= prefix.len() && s[..prefix.len()].eq_ignore_ascii_case(prefix))
        .then(|| &s[prefix.len()..])
}

/// First match of `(?im)^Set-Cookie: (mw[a-z0-9_.-]+=TOKEN);` in the host's reply.
pub fn cookie(reply: &[u8], token: &str) -> Option<String> {
    let starts = std::iter::once(0).chain(
        reply
            .iter()
            .enumerate()
            .filter(|(_, b)| **b == b'\n')
            .map(|(i, _)| i + 1),
    );
    for start in starts {
        let line = &reply[start..];
        let Some(rest) = strip_ci(line, b"Set-Cookie: mw") else {
            continue;
        };
        let name = rest
            .iter()
            .take_while(|b| b.is_ascii_alphanumeric() || b"_.-".contains(b))
            .count();
        let tail = (name > 0)
            .then(|| rest[name..].strip_prefix(b"="))
            .flatten()
            .and_then(|r| strip_ci(r, token.as_bytes()));
        if tail.is_some_and(|t| t.first() == Some(&b';')) {
            let begin = b"Set-Cookie: ".len();
            let end = begin + 2 + name + 1 + token.len();
            return Some(String::from_utf8_lossy(&line[begin..end]).into_owned());
        }
    }
    None
}

fn exchange_request(port: u16, token: &str) -> Vec<u8> {
    format!("GET /{token} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n")
        .into_bytes()
}

fn proxy_request(path: &str, port: u16, cookie: &str) -> Vec<u8> {
    format!(
        "GET {path} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nCookie: {cookie}\r\nConnection: close\r\n\r\n"
    )
    .into_bytes()
}

fn ssh_args(alias: &str, port: u16) -> [String; 7] {
    [
        "-T",
        "-oBatchMode=yes",
        "-oStrictHostKeyChecking=yes",
        "-oClearAllForwardings=yes",
        "-W",
        &format!("127.0.0.1:{port}"),
        alias,
    ]
    .map(String::from)
}

/// `subprocess.run(..., input=, capture_output=True, timeout=, check=True).stdout`
fn run(mut cmd: Command, input: Vec<u8>, timeout: Duration) -> Result<Vec<u8>, String> {
    let deadline = Instant::now() + timeout;
    let mut child = cmd
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| e.to_string())?;
    let mut stdin = child.stdin.take().unwrap();
    thread::spawn(move || {
        let _ = stdin.write_all(&input);
    });
    let mut stdout = child.stdout.take().unwrap();
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let mut out = Vec::new();
        let _ = tx.send(stdout.read_to_end(&mut out).map(|_| out));
    });
    let out = match rx.recv_timeout(deadline.saturating_duration_since(Instant::now())) {
        Ok(Ok(out)) => out,
        Ok(Err(e)) => return stop(&mut child, e.to_string()),
        Err(_) => return stop(&mut child, "timed out".into()),
    };
    loop {
        match child.try_wait() {
            Ok(Some(status)) if status.success() => return Ok(out),
            Ok(Some(status)) => return Err(status.to_string()),
            Ok(None) if Instant::now() >= deadline => return stop(&mut child, "timed out".into()),
            Ok(None) => thread::sleep(Duration::from_millis(5)),
            Err(e) => return stop(&mut child, e.to_string()),
        }
    }
}

fn stop(child: &mut Child, why: String) -> Result<Vec<u8>, String> {
    let _ = child.kill();
    let _ = child.wait();
    Err(why)
}

fn ssh(alias: &str, port: u16, input: Vec<u8>, timeout: Duration) -> Result<Vec<u8>, String> {
    let mut cmd = Command::new("ssh");
    cmd.args(ssh_args(alias, port));
    run(cmd, input, timeout)
}

unsafe extern "C" {
    fn setsid() -> i32;
}

/// Exchange the host-side capability once, then expose a laptop URL served by a detached
/// `millwright __preview-serve ALIAS`.
pub fn start(alias: &str, answer: &Value) -> Result<Value, String> {
    let (port, token) = destination(answer, now())?;
    if !valid_alias(alias) {
        return Err("invalid alias".into());
    }
    let reply = ssh(
        alias,
        port,
        exchange_request(port, &token),
        Duration::from_secs(15),
    )
    .map_err(|e| format!("preview exchange failed: {e}"))?;
    let cookie = cookie(&reply, &token).ok_or("host did not authorize preview")?;
    let mut serving = answer.clone();
    serving["cookie"] = Value::String(cookie);
    let mut cmd = Command::new(env::current_exe().map_err(|e| e.to_string())?);
    cmd.args([SERVE, alias])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    // SAFETY: setsid is async-signal-safe and touches no memory of the parent.
    unsafe {
        cmd.pre_exec(|| {
            if setsid() == -1 {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let mut child = cmd.spawn().map_err(|e| e.to_string())?;
    let mut stdin = child.stdin.take().unwrap();
    let _ = writeln!(stdin, "{serving}");
    drop(stdin);
    let mut line = String::new();
    let _ = BufReader::new(child.stdout.take().unwrap()).read_line(&mut line);
    let local: u16 = line
        .trim()
        .parse()
        .map_err(|_| "preview tunnel did not start")?;
    let mut out = answer.clone();
    out["url"] = Value::String(format!("http://127.0.0.1:{local}/{token}"));
    Ok(out)
}

/// Entry point of the internal subcommand. Refuses anything but the answer `start` writes.
pub fn serve_main(args: &[String]) -> Result<(), String> {
    let [alias] = args else {
        return Err("internal command".into());
    };
    if io::stdin().is_terminal() {
        return Err("internal command".into());
    }
    let mut data = Vec::new();
    io::stdin()
        .take(1 << 20)
        .read_to_end(&mut data)
        .map_err(|e| e.to_string())?;
    let answer: Value = serde_json::from_slice(&data).map_err(|_| INVALID)?;
    serve(alias, &answer)
}

struct Tunnel {
    alias: String,
    port: u16,
    token: String,
    remote: String,
    cookie: String,
    expiry: f64,
    local: u16,
}

fn serve(alias: &str, answer: &Value) -> Result<(), String> {
    let (port, token) = destination(answer, now())?;
    if !valid_alias(alias) {
        return Err("invalid alias".into());
    }
    let remote = answer["cookie"].as_str().ok_or(INVALID)?.to_owned();
    let expiry = answer["expires"].as_f64().ok_or(INVALID)?;
    let mut random = [0u8; 48];
    fs::File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut random))
        .map_err(|e| e.to_string())?;
    let hex = |b: &[u8]| b.iter().map(|x| format!("{x:02x}")).collect::<String>();
    let cookie = format!("mw{}={}", hex(&random[..16]), hex(&random[16..]));
    let listener = TcpListener::bind(("127.0.0.1", 0)).map_err(|e| e.to_string())?;
    let local = listener.local_addr().map_err(|e| e.to_string())?.port();
    let mut out = io::stdout();
    writeln!(out, "{local}")
        .and_then(|()| out.flush())
        .map_err(|e| e.to_string())?;
    let tunnel = Arc::new(Tunnel {
        alias: alias.into(),
        port,
        token,
        remote,
        cookie,
        expiry,
        local,
    });
    thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            let tunnel = tunnel.clone();
            thread::spawn(move || handle(stream, &tunnel));
        }
    });
    // Stop serving at expiry; returning ends the process and any request still in flight.
    while now() < expiry {
        thread::sleep(Duration::from_secs_f64((expiry - now()).clamp(0.001, 1.0)));
    }
    Ok(())
}

fn handle(stream: TcpStream, tunnel: &Tunnel) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));
    let reply = respond(&mut BufReader::new(&stream), tunnel);
    if let Some(bytes) = reply {
        let _ = (&stream).write_all(&bytes);
    }
    let _ = stream.shutdown(Shutdown::Write);
}

/// What `BaseHTTPRequestHandler` knows when it answers.
struct Request {
    version: String,
    command: Option<String>,
}

fn error_page(code: u16, message: &str, explain: &str) -> String {
    format!(
        "<!DOCTYPE HTML>
<html lang=\"en\">
    <head>
        <meta charset=\"utf-8\">
        <style type=\"text/css\">
            :root {{
                color-scheme: light dark;
            }}
        </style>
        <title>Error response</title>
    </head>
    <body>
        <h1>Error response</h1>
        <p>Error code: {code}</p>
        <p>Message: {message}.</p>
        <p>Error code explanation: {code} - {explain}.</p>
    </body>
</html>
"
    )
}

fn phrases(code: u16) -> (&'static str, &'static str) {
    match code {
        303 => ("See Other", "Object moved -- see Method and URL list"),
        400 => ("Bad Request", "Bad request syntax or unsupported method"),
        403 => (
            "Forbidden",
            "Request forbidden -- authorization will not help",
        ),
        404 => ("Not Found", "Nothing matches the given URI"),
        410 => (
            "Gone",
            "URI no longer exists and has been permanently removed",
        ),
        414 => ("URI Too Long", "URI is too long"),
        431 => (
            "Request Header Fields Too Large",
            "The server is unwilling to process the request because its header fields are too large",
        ),
        501 => ("Not Implemented", "Server does not support this operation"),
        502 => ("Bad Gateway", "Invalid responses from another server/proxy"),
        505 => ("HTTP Version Not Supported", "Cannot fulfill request"),
        _ => ("???", "???"),
    }
}

/// Response headers are omitted for an HTTP/0.9 request, as in `http.server`.
struct Reply {
    http09: bool,
    out: Vec<u8>,
}

impl Reply {
    fn new(req: &Request) -> Self {
        Reply {
            http09: req.version == "HTTP/0.9",
            out: Vec::new(),
        }
    }
    fn line(&mut self, text: &str) {
        if !self.http09 {
            // Latin-1, like http.server. Every character here comes from Latin-1 input.
            self.out.extend(text.chars().map(|c| c as u32 as u8));
            self.out.extend(b"\r\n");
        }
    }
    fn status(&mut self, code: u16, message: &str) {
        self.line(&format!("HTTP/1.0 {code} {message}"));
        let secs = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0, |d| d.as_secs());
        self.line(&format!("Date: {}", http_date(secs)));
    }
}

fn error(req: &Request, code: u16, message: Option<String>, explain: Option<&str>) -> Vec<u8> {
    let (short, long) = phrases(code);
    let message = message.unwrap_or_else(|| short.into());
    let body = error_page(
        code,
        &html_escape(&message),
        &html_escape(explain.unwrap_or(long)),
    )
    .into_bytes();
    let mut reply = Reply::new(req);
    reply.status(code, &message);
    reply.line("Connection: close");
    reply.line("Content-Type: text/html;charset=utf-8");
    reply.line(&format!("Content-Length: {}", body.len()));
    reply.line("");
    if req.command.as_deref() != Some("HEAD") {
        reply.out.extend(body);
    }
    reply.out
}

fn respond(r: &mut impl BufRead, tunnel: &Tunnel) -> Option<Vec<u8>> {
    let raw = read_line(r, 65537).ok()?;
    if raw.len() > 65536 {
        let req = Request {
            version: String::new(),
            command: Some(String::new()),
        };
        return Some(error(&req, 414, None, None));
    }
    if raw.is_empty() {
        return None;
    }
    let text = latin1(&raw);
    let line = text.trim_end_matches(['\r', '\n']);
    let words = py_split(line);
    let mut req = Request {
        version: "HTTP/0.9".into(),
        command: None,
    };
    if words.is_empty() {
        return None;
    }
    if words.len() >= 3 {
        let version = words[words.len() - 1];
        let Some((number, base)) = http_version(version) else {
            let message = format!("Bad request version ({})", py_repr(version));
            return Some(error(&req, 400, Some(message), None));
        };
        if number >= (2, 0) {
            let message = format!("Invalid HTTP version ({base})");
            return Some(error(&req, 505, Some(message), None));
        }
        req.version = version.into();
    }
    if !(2..=3).contains(&words.len()) {
        let message = format!("Bad request syntax ({})", py_repr(line));
        return Some(error(&req, 400, Some(message), None));
    }
    let (command, mut path) = (words[0], words[1].to_owned());
    let http09 = words.len() == 2;
    if http09 && command != "GET" {
        let message = format!("Bad HTTP/0.9 request type ({})", py_repr(command));
        return Some(error(&req, 400, Some(message), None));
    }
    req.command = Some(command.into());
    if path.starts_with("//") {
        path = format!("/{}", path.trim_start_matches('/'));
    }
    let headers = if http09 {
        Vec::new()
    } else {
        match read_headers(r) {
            Ok(headers) => headers,
            Err(HeaderError::Long) => {
                let explain = "got more than 65536 bytes when reading header line";
                return Some(error(
                    &req,
                    431,
                    Some("Line too long".into()),
                    Some(explain),
                ));
            }
            Err(HeaderError::Many) => {
                let explain = "got more than 100 headers";
                return Some(error(
                    &req,
                    431,
                    Some("Too many headers".into()),
                    Some(explain),
                ));
            }
            Err(HeaderError::Io) => return None,
        }
    };
    if command != "GET" {
        let message = format!("Unsupported method ({})", py_repr(command));
        return Some(error(&req, 501, Some(message), None));
    }
    Some(get(&req, &path, &headers, tunnel))
}

fn get(req: &Request, path: &str, headers: &[(String, String)], t: &Tunnel) -> Vec<u8> {
    let host = format!("127.0.0.1:{}", t.local);
    if header(headers, "Host") != Some(host.as_str()) || now() >= t.expiry {
        return error(req, 403, None, None);
    }
    if path == format!("/{}", t.token) {
        let mut reply = Reply::new(req);
        reply.status(303, "See Other");
        reply.line("Location: /");
        reply.line("Referrer-Policy: no-referrer");
        reply.line(&format!(
            "Set-Cookie: {}; Path=/; HttpOnly; SameSite=Strict",
            t.cookie
        ));
        reply.line("");
        return reply.out;
    }
    let cookies = header(headers, "Cookie").unwrap_or("");
    if !cookies.split("; ").any(|c| c == t.cookie) {
        return error(req, 403, None, None);
    }
    if !PATHS.contains(&path) {
        return error(req, 404, None, None);
    }
    // Resolve only this loopback destination using a fresh SSH channel per GET.
    // Do not forward browser headers, other cookies or URL parameters.
    let wait = (t.expiry - now()).clamp(1.0, 15.0);
    let request = proxy_request(path, t.port, &t.remote);
    let Ok(data) = ssh(&t.alias, t.port, request, Duration::from_secs_f64(wait)) else {
        return error(req, 502, None, None);
    };
    if !data.starts_with(b"HTTP/1.") || now() >= t.expiry {
        return error(req, 410, None, None);
    }
    data
}

/// `(major, minor)` and the text after `HTTP/`, or None where http.server answers 400.
fn http_version(version: &str) -> Option<((u64, u64), &str)> {
    let base = version.strip_prefix("HTTP/")?;
    let (major, minor) = base.split_once('.')?;
    let number = |s: &str| {
        (!s.is_empty() && s.len() <= 10 && s.bytes().all(|b| b.is_ascii_digit()))
            .then(|| s.parse::<u64>().unwrap())
    };
    Some(((number(major)?, number(minor)?), base))
}

/// `file.readline(limit)` on the connection.
fn read_line(r: &mut impl BufRead, limit: usize) -> io::Result<Vec<u8>> {
    let mut out = Vec::new();
    while out.len() < limit {
        let buf = match r.fill_buf() {
            Ok(buf) => buf,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        };
        if buf.is_empty() {
            break;
        }
        let take = buf.len().min(limit - out.len());
        if let Some(i) = buf[..take].iter().position(|&b| b == b'\n') {
            out.extend_from_slice(&buf[..=i]);
            r.consume(i + 1);
            break;
        }
        out.extend_from_slice(&buf[..take]);
        r.consume(take);
    }
    Ok(out)
}

enum HeaderError {
    Long,
    Many,
    Io,
}

/// `http.client.parse_headers`: at most 100 lines of at most 65536 bytes each.
fn read_headers(r: &mut impl BufRead) -> Result<Vec<(String, String)>, HeaderError> {
    let mut lines = Vec::new();
    loop {
        let line = read_line(r, 65537).map_err(|_| HeaderError::Io)?;
        if line.len() > 65536 {
            return Err(HeaderError::Long);
        }
        let end = matches!(line.as_slice(), b"\r\n" | b"\n" | b"");
        lines.push(line);
        if lines.len() > 100 {
            return Err(HeaderError::Many);
        }
        if end {
            break;
        }
    }
    Ok(parse_headers(&latin1(&lines.concat())))
}

/// The email feed parser with the compat32 policy, as `http.client` uses it.
fn parse_headers(text: &str) -> Vec<(String, String)> {
    let mut lines = Vec::new();
    let (bytes, mut start, mut i) = (text.as_bytes(), 0, 0);
    while i < bytes.len() {
        if bytes[i] == b'\n' || bytes[i] == b'\r' {
            if bytes[i] == b'\r' && bytes.get(i + 1) == Some(&b'\n') {
                i += 1;
            }
            lines.push(&text[start..=i]);
            start = i + 1;
        }
        i += 1;
    }
    if start < bytes.len() {
        lines.push(&text[start..]);
    }
    let field = |c: char| ('\x21'..='\x39').contains(&c) || ('\x3b'..='\x7e').contains(&c);
    let header_line = |l: &&str| {
        l.starts_with("From ")
            || l.starts_with([' ', '\t'])
            || l.trim_start_matches(field).starts_with(':')
    };
    let lines: Vec<&str> = lines.into_iter().take_while(header_line).collect();
    let mut out = Vec::new();
    let mut current: Option<Vec<&str>> = None;
    let finish = |source: Option<Vec<&str>>, out: &mut Vec<(String, String)>| {
        if let Some(source) = source {
            let (name, first) = source[0].split_once(':').unwrap();
            let value = [first]
                .iter()
                .chain(&source[1..])
                .copied()
                .collect::<String>();
            let value = value.trim_start_matches([' ', '\t', '\r', '\n']);
            out.push((name.into(), value.trim_end_matches(['\r', '\n']).into()));
        }
    };
    for (n, &line) in lines.iter().enumerate() {
        if line.starts_with([' ', '\t']) {
            if let Some(source) = current.as_mut() {
                source.push(line);
            }
            continue;
        }
        finish(current.take(), &mut out);
        if line.starts_with("From ") {
            if n + 1 == lines.len() {
                return out;
            }
            continue;
        }
        if !line.starts_with(':') {
            current = Some(vec![line]);
        }
    }
    finish(current, &mut out);
    out
}

fn header<'a>(headers: &'a [(String, String)], name: &str) -> Option<&'a str> {
    headers
        .iter()
        .find(|(k, _)| k.eq_ignore_ascii_case(name))
        .map(|(_, v)| v.as_str())
}

fn latin1(bytes: &[u8]) -> String {
    bytes.iter().map(|&b| b as char).collect()
}

/// `str.split()` for Latin-1 text.
fn py_split(s: &str) -> Vec<&str> {
    s.split(|c| " \t\n\x0b\x0c\r\x1c\x1d\x1e\x1f\u{85}\u{a0}".contains(c))
        .filter(|w| !w.is_empty())
        .collect()
}

/// `repr(str)` for Latin-1 text.
fn py_repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::from(quote);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            ' '..='~' => out.push(c),
            '\u{a1}'..='\u{ff}' if c != '\u{ad}' => out.push(c),
            c => out.push_str(&format!("\\x{:02x}", c as u32)),
        }
    }
    out.push(quote);
    out
}

/// `html.escape(s, quote=False)`
fn html_escape(s: &str) -> String {
    s.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
}

/// `email.utils.formatdate(secs, usegmt=True)`
fn http_date(secs: u64) -> String {
    let (days, rem) = ((secs / 86400) as i64, secs % 86400);
    let weekday = ["Thu", "Fri", "Sat", "Sun", "Mon", "Tue", "Wed"][(days % 7) as usize];
    let z = days + 719_468;
    let (era, doe) = (z.div_euclid(146_097), z.rem_euclid(146_097));
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    let months = [
        "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
    ];
    format!(
        "{weekday}, {day:02} {} {year:04} {:02}:{:02}:{:02} GMT",
        months[month as usize - 1],
        rem / 3600,
        rem / 60 % 60,
        rem % 60
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const TOKEN: &str = "0123456789abcdef0123456789abcdef";
    const NOW: f64 = 1_800_000_000.25;

    fn answer(url: &str, expires: f64) -> Value {
        json!({"url": url, "expires": expires})
    }

    #[test]
    fn destination_accepts_only_a_loopback_capability() {
        let url = format!("http://127.0.0.1:8080/{TOKEN}");
        assert_eq!(
            destination(&answer(&url, NOW + 60.0), NOW),
            Ok((8080, TOKEN.into()))
        );
        for (port, ok) in [
            ("1023", None),
            ("1024", Some(1024)),
            ("01024", Some(1024)),
            ("65535", Some(65535)),
            ("65536", None),
            ("99999", None),
            ("008080", None),
            ("", None),
            ("80a", None),
        ] {
            let url = format!("http://127.0.0.1:{port}/{TOKEN}");
            let got = destination(&answer(&url, NOW + 60.0), NOW).ok();
            assert_eq!(got.map(|x| x.0), ok, "{port}");
        }
        for url in [
            format!("https://127.0.0.1:8080/{TOKEN}"),
            format!("http://localhost:8080/{TOKEN}"),
            format!("http://127.0.0.10:8080/{TOKEN}"),
            format!("http://127.0.0.1:8080/{}", TOKEN.to_uppercase()),
            format!("http://127.0.0.1:8080/{}", &TOKEN[1..]),
            format!("http://127.0.0.1:8080/{TOKEN}0"),
            format!("http://127.0.0.1:8080/{TOKEN}/"),
            format!("http://127.0.0.1:8080/{TOKEN}?x"),
            format!(" http://127.0.0.1:8080/{TOKEN}"),
            format!("http://127.0.0.1:8080//{}", &TOKEN[1..]),
            format!("http://127.0.0.1:８０８０/{TOKEN}"),
        ] {
            let err = destination(&answer(&url, NOW + 60.0), NOW);
            assert_eq!(err, Err(INVALID.into()), "{url}");
        }
    }

    #[test]
    fn destination_expiry_bounds() {
        let url = format!("http://127.0.0.1:8080/{TOKEN}");
        for (expires, ok) in [
            (json!(NOW), false),
            (json!(NOW - 1.0), false),
            (json!(NOW + 0.001), true),
            (json!(NOW + 905.0), true),
            (json!(NOW + 905.01), false),
            (json!(1_800_000_600_u64), true),
            (json!("1800000600"), false),
            (json!(true), false),
            (Value::Null, false),
        ] {
            let a = json!({"url": url, "expires": expires});
            assert_eq!(destination(&a, NOW).is_ok(), ok, "{expires}");
        }
        assert!(destination(&json!({"expires": NOW + 60.0}), NOW).is_err());
        assert!(destination(&json!({"url": 5, "expires": NOW + 60.0}), NOW).is_err());
        assert!(destination(&json!([]), NOW).is_err());
    }

    #[test]
    fn alias() {
        for ok in ["host", "user@host.example", "a-b", "_x", ".x", "@x", "h0-"] {
            assert!(valid_alias(ok), "{ok}");
        }
        for bad in [
            "",
            "-x",
            "a b",
            "a/b",
            "ä",
            "a:b",
            "a\n",
            "-oProxyCommand=x",
        ] {
            assert!(!valid_alias(bad), "{bad}");
        }
    }

    #[test]
    fn cookie_extraction() {
        let hit = |reply: &str| cookie(reply.as_bytes(), TOKEN);
        let want = Some(format!("mwenv={TOKEN}"));
        assert_eq!(
            hit(&format!(
                "HTTP/1.0 303 See Other\r\nSet-Cookie: mwenv={TOKEN}; Path=/\r\n\r\n"
            )),
            want
        );
        assert_eq!(hit(&format!("set-cookie: mwenv={TOKEN};")), want);
        assert_eq!(
            hit(&format!(
                "X\nSET-COOKIE: MW.E_n-V={};",
                TOKEN.to_uppercase()
            )),
            Some(format!("MW.E_n-V={}", TOKEN.to_uppercase()))
        );
        let first = format!("Set-Cookie: mwa={TOKEN};\nSet-Cookie: mwb={TOKEN};");
        assert_eq!(hit(&first), Some(format!("mwa={TOKEN}")));
        let skip = format!("Set-Cookie: mwa=x;\r\nSet-Cookie: mwb={TOKEN};");
        assert_eq!(hit(&skip), Some(format!("mwb={TOKEN}")));
        for miss in [
            format!(" Set-Cookie: mwenv={TOKEN};"),
            format!("X-Set-Cookie: mwenv={TOKEN};"),
            format!("Set-Cookie:mwenv={TOKEN};"),
            format!("Set-Cookie:  mwenv={TOKEN};"),
            format!("Set-Cookie: mw={TOKEN};"),
            format!("Set-Cookie: env={TOKEN};"),
            format!("Set-Cookie: mwe v={TOKEN};"),
            format!("Set-Cookie: mwenv={TOKEN}"),
            format!("Set-Cookie: mwenv={TOKEN}0;"),
            format!("Set-Cookie: mwenv= {TOKEN};"),
            format!("X\rSet-Cookie: mwenv={TOKEN};"),
            String::new(),
        ] {
            assert_eq!(hit(&miss), None, "{miss:?}");
        }
    }

    #[test]
    fn request_bytes() {
        assert_eq!(
            exchange_request(8080, TOKEN),
            format!("GET /{TOKEN} HTTP/1.0\r\nHost: 127.0.0.1:8080\r\nConnection: close\r\n\r\n")
                .into_bytes()
        );
        assert_eq!(
            proxy_request("/health", 8080, "mwenv=x"),
            b"GET /health HTTP/1.0\r\nHost: 127.0.0.1:8080\r\nCookie: mwenv=x\r\nConnection: close\r\n\r\n"
        );
        assert_eq!(
            ssh_args("box", 8080),
            [
                "-T",
                "-oBatchMode=yes",
                "-oStrictHostKeyChecking=yes",
                "-oClearAllForwardings=yes",
                "-W",
                "127.0.0.1:8080",
                "box"
            ]
        );
    }

    #[test]
    fn subprocess_timeout_and_exit_status() {
        let started = Instant::now();
        let mut slow = Command::new("sleep");
        slow.arg("5");
        assert_eq!(
            run(slow, vec![], Duration::from_millis(300)),
            Err("timed out".into())
        );
        assert!(started.elapsed() < Duration::from_secs(3));
        assert_eq!(
            run(
                Command::new("cat"),
                b"echo".to_vec(),
                Duration::from_secs(5)
            ),
            Ok(b"echo".to_vec())
        );
        assert!(run(Command::new("false"), vec![], Duration::from_secs(5)).is_err());
        let missing = Command::new("/nonexistent/millwright-ssh");
        assert!(run(missing, vec![], Duration::from_secs(5)).is_err());
    }

    #[test]
    fn python_text_helpers() {
        assert_eq!(
            py_split("x\x1cy\u{85}z\u{a0}w  v"),
            ["x", "y", "z", "w", "v"]
        );
        assert_eq!(
            py_repr("a\u{85}\u{a0}\u{ad}\u{e9}\x7f\x1f\"x"),
            r#"'a\x85\xa0\xadé\x7f\x1f"x'"#
        );
        assert_eq!(py_repr("it's"), r#""it's""#);
        assert_eq!(py_repr("both'\""), r#"'both\'"'"#);
        assert_eq!(py_repr("a\\b\tc"), r"'a\\b\tc'");
        assert_eq!(html_escape("<a & 'b'>"), "&lt;a &amp; 'b'&gt;");
        assert_eq!(http_date(0), "Thu, 01 Jan 1970 00:00:00 GMT");
        assert_eq!(http_date(1_798_675_200), "Thu, 31 Dec 2026 00:00:00 GMT");
        assert_eq!(http_date(951_782_400), "Tue, 29 Feb 2000 00:00:00 GMT");
        assert_eq!(http_date(4_102_444_799), "Thu, 31 Dec 2099 23:59:59 GMT");
        assert_eq!(http_version("HTTP/1.1"), Some(((1, 1), "1.1")));
        assert_eq!(http_version("HTTP/01.00"), Some(((1, 0), "01.00")));
        for bad in [
            "HTTP/1",
            "HTTP/1.1.1",
            "HTTP/1.",
            "HTTP/a.1",
            "http/1.0",
            "HTTP/12345678901.0",
        ] {
            assert_eq!(http_version(bad), None, "{bad}");
        }
    }

    #[test]
    fn header_parsing_follows_the_email_parser() {
        let h = parse_headers(
            "Host:  127.0.0.1:9 \r\nX: a\r\n\tb\r\nhost: second\r\n: none\r\nCookie: c\r\n\r\nAfter: x\r\n",
        );
        assert_eq!(header(&h, "HOST"), Some("127.0.0.1:9 "));
        assert_eq!(header(&h, "x"), Some("a\r\n\tb"));
        assert_eq!(header(&h, "cookie"), Some("c"));
        assert_eq!(header(&h, "after"), None);
        // A line that is not a header ends the headers.
        let h = parse_headers("A: 1\r\nHost : x\r\nB: 2\r\n\r\n");
        assert_eq!((header(&h, "a"), header(&h, "b")), (Some("1"), None));
        // Leading continuation lines and unix-from lines are skipped; a bare CR ends a line.
        let h = parse_headers(" lost\r\nFrom x\r\nA: 1\rB: 2\nC:3");
        let want = [("A", "1"), ("B", "2"), ("C", "3")];
        assert_eq!(h, want.map(|(a, b)| (a.to_string(), b.to_string())));
    }

    fn tunnel() -> Tunnel {
        Tunnel {
            alias: "box".into(),
            port: 8080,
            token: TOKEN.into(),
            remote: "mwenv=x".into(),
            cookie: "mwlocal=secret".into(),
            expiry: now() + 600.0,
            local: 4000,
        }
    }

    fn ask(request: &str) -> Option<String> {
        let mut r = io::Cursor::new(request.as_bytes().to_vec());
        respond(&mut r, &tunnel()).map(|b| latin1(&b))
    }

    fn status(request: &str) -> String {
        ask(request)
            .unwrap()
            .lines()
            .next()
            .unwrap_or("")
            .to_owned()
    }

    #[test]
    fn request_checks_in_order() {
        let host = "Host: 127.0.0.1:4000\r\n";
        let ok = format!("{host}Cookie: a=b; mwlocal=secret\r\n\r\n");
        assert_eq!(
            status("GET / HTTP/1.1\r\nHost: 127.0.0.1:4001\r\n\r\n"),
            "HTTP/1.0 403 Forbidden"
        );
        assert_eq!(status("GET / HTTP/1.1\r\n\r\n"), "HTTP/1.0 403 Forbidden");
        let redirect = ask(&format!("GET /{TOKEN} HTTP/1.1\r\n{host}\r\n")).unwrap();
        assert!(
            redirect.starts_with("HTTP/1.0 303 See Other\r\nDate: "),
            "{redirect}"
        );
        assert!(redirect.ends_with(
            "\r\nLocation: /\r\nReferrer-Policy: no-referrer\r\nSet-Cookie: mwlocal=secret; Path=/; HttpOnly; SameSite=Strict\r\n\r\n"
        ));
        assert_eq!(
            status(&format!("GET ///{TOKEN} HTTP/1.1\r\n{host}\r\n")),
            "HTTP/1.0 303 See Other"
        );
        assert_eq!(
            status(&format!("GET / HTTP/1.1\r\n{host}\r\n")),
            "HTTP/1.0 403 Forbidden"
        );
        let wrong = format!("GET / HTTP/1.1\r\n{host}Cookie: mwlocal=secret;\r\n\r\n");
        assert_eq!(status(&wrong), "HTTP/1.0 403 Forbidden");
        assert_eq!(
            status(&format!("GET /x HTTP/1.1\r\n{ok}")),
            "HTTP/1.0 404 Not Found"
        );
        assert_eq!(
            status(&format!("GET /?a HTTP/1.1\r\n{ok}")),
            "HTTP/1.0 404 Not Found"
        );
        let post = ask(&format!("POST / HTTP/1.1\r\n{ok}")).unwrap();
        assert!(post.starts_with("HTTP/1.0 501 Unsupported method ('POST')\r\n"));
        assert!(post.contains("<p>Message: Unsupported method ('POST').</p>"));
        let head = ask(&format!("HEAD / HTTP/1.1\r\n{ok}")).unwrap();
        assert!(head.ends_with("Content-Length: 482\r\n\r\n"), "{head}");
    }

    #[test]
    fn malformed_requests_answer_like_http_server() {
        assert_eq!(ask(""), None);
        assert_eq!(ask(" \r\n"), None);
        // Errors raised before a version is known omit the status line and headers.
        let syntax = ask("FOO\r\n").unwrap();
        assert!(syntax.starts_with("<!DOCTYPE HTML>"));
        assert!(syntax.contains("Message: Bad request syntax ('FOO')."));
        assert!(
            ask("GET / HTTP/x\r\n\r\n")
                .unwrap()
                .contains("Bad request version ('HTTP/x')")
        );
        assert!(
            ask("GET / HTTP/2.0\r\n\r\n")
                .unwrap()
                .contains("Invalid HTTP version (2.0)")
        );
        assert!(
            ask("POST /\r\n")
                .unwrap()
                .contains("Bad HTTP/0.9 request type ('POST')")
        );
        assert!(ask("GET /\r\n").unwrap().starts_with("<!DOCTYPE HTML>"));
        assert_eq!(
            status("GET / x HTTP/1.1\r\n\r\n"),
            r"HTTP/1.0 400 Bad request syntax ('GET / x HTTP/1.1')"
        );
        assert_eq!(
            ask(&format!(
                "GET /{TOKEN} HTTP/0.9\r\nHost: 127.0.0.1:4000\r\n\r\n"
            )),
            Some(String::new())
        );
        assert_eq!(
            status(&format!("GET /{} HTTP/1.0\r\n", "a".repeat(70000))),
            "HTTP/1.0 414 URI Too Long"
        );
        let many = format!("GET / HTTP/1.0\r\n{}\r\n", "A: b\r\n".repeat(100));
        assert_eq!(status(&many), "HTTP/1.0 431 Too many headers");
        let long = format!("GET / HTTP/1.0\r\nA: {}\r\n\r\n", "b".repeat(70000));
        assert_eq!(status(&long), "HTTP/1.0 431 Line too long");
        let fine = format!("GET / HTTP/1.0\r\n{}\r\n", "A: b\r\n".repeat(99));
        assert_eq!(status(&fine), "HTTP/1.0 403 Forbidden");
    }
}
