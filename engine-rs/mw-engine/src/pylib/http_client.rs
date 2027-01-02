//! The part of Python's `http.client` (3.14) that the ported operator scripts use:
//! `HTTPSConnection(host, timeout=t)`, one `request("GET", target, headers=...)`, `getresponse()`,
//! `status`, `getheader` and `read(amt)`, with the default SSL context.
//!
//! - The request carries `Host` and `Accept-Encoding: identity` first, then the given headers in
//!   order, as `putrequest` and `putheader` send them. No proxy environment, no redirect.
//! - The status line, headers and body are read as `HTTPResponse` reads them: at most 100 header
//!   lines of at most 65,536 bytes each, `Transfer-Encoding: chunked` or `Content-Length` (Python's
//!   `int()`), and a body that runs to the close otherwise. A short body is returned as it is, and a
//!   broken chunk is an `IncompleteRead`.
//! - Trust: `SSL_CERT_FILE` and `SSL_CERT_DIR` when set, as OpenSSL reads them, else the platform's
//!   store. OpenSSL also adds its default directory when only `SSL_CERT_FILE` is set; this does not,
//!   so it can only be stricter. TLS 1.2 or later, with the host name checked.
//!
//! Debug builds alone connect to the address in `MW_DEBUG_CONNECT` (`HOST=IP:PORT`) in place of
//! `HOST`, still verifying `HOST`'s certificate, so tests can stand in for a server. Release builds
//! ignore it.

use std::io::{BufRead, BufReader, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::sync::Arc;
use std::time::Duration;

/// How Python would fail: an `OSError` (including `ssl.SSLError` and `socket.timeout`), an
/// `http.client.HTTPException`, or a `ValueError` for a header it refuses to send.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Failure {
    Os,
    Http,
    Value,
}

const MAXLINE: usize = 65536;
const MAXHEADERS: usize = 100;

type Stream = rustls::StreamOwned<rustls::ClientConnection, TcpStream>;

enum Body {
    Length(usize),
    Chunked { left: Option<usize>, done: bool },
    Close,
}

pub struct Response {
    pub status: u16,
    headers: Vec<(String, String)>,
    body: Body,
    reader: BufReader<Stream>,
    eof: bool,
}

/// `str.lower()` of an ASCII header name; names are latin-1 text.
fn lower(s: &str) -> String {
    s.to_lowercase()
}

impl Response {
    /// `getheader(name)`: every value of the header, joined with `", "`; `None` if absent.
    pub fn getheader(&self, name: &str) -> Option<String> {
        let name = lower(name);
        let values: Vec<&str> = self
            .headers
            .iter()
            .filter(|(k, _)| lower(k) == name)
            .map(|(_, v)| v.as_str())
            .collect();
        (!values.is_empty()).then(|| values.join(", "))
    }

    /// `headers.get(name)`: the first value.
    fn first(&self, name: &str) -> Option<&str> {
        let name = lower(name);
        self.headers
            .iter()
            .find(|(k, _)| lower(k) == name)
            .map(|(_, v)| v.as_str())
    }

    /// `read(amt)`.
    pub fn read(&mut self, amt: usize) -> Result<Vec<u8>, Failure> {
        match self.body {
            Body::Length(length) => {
                let want = amt.min(length);
                let data = self.take(want)?;
                self.body = Body::Length(length - data.len());
                Ok(data)
            }
            Body::Close => self.take(amt),
            Body::Chunked { .. } => self.chunked(amt),
        }
    }

    /// `fp.read(n)` on the buffered socket file: up to `n` bytes, fewer only at the end.
    fn take(&mut self, n: usize) -> Result<Vec<u8>, Failure> {
        let mut out = Vec::new();
        while out.len() < n && !self.eof {
            let buf = match self.reader.fill_buf() {
                Ok(b) => b,
                Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => {
                    // `suppress_ragged_eofs`: a close without close_notify is the end.
                    self.eof = true;
                    break;
                }
                Err(_) => return Err(Failure::Os),
            };
            if buf.is_empty() {
                self.eof = true;
                break;
            }
            let k = buf.len().min(n - out.len());
            out.extend_from_slice(&buf[..k]);
            self.reader.consume(k);
        }
        Ok(out)
    }

    /// `_safe_read(n)`: exactly `n` bytes or `IncompleteRead`.
    fn exact(&mut self, n: usize) -> Result<Vec<u8>, Failure> {
        let data = self.take(n)?;
        if data.len() < n {
            return Err(Failure::Http);
        }
        Ok(data)
    }

    /// `fp.readline(limit)`.
    fn line(&mut self, limit: usize) -> Result<Vec<u8>, Failure> {
        let mut out = Vec::new();
        while out.len() < limit && !self.eof {
            let buf = match self.reader.fill_buf() {
                Ok(b) => b,
                Err(e) if e.kind() == std::io::ErrorKind::UnexpectedEof => {
                    self.eof = true;
                    break;
                }
                Err(_) => return Err(Failure::Os),
            };
            if buf.is_empty() {
                self.eof = true;
                break;
            }
            let room = limit - out.len();
            let (k, end) = match buf.iter().take(room).position(|&b| b == b'\n') {
                Some(i) => (i + 1, true),
                None => (buf.len().min(room), false),
            };
            out.extend_from_slice(&buf[..k]);
            self.reader.consume(k);
            if end {
                break;
            }
        }
        Ok(out)
    }

    /// `_read_chunked(amt)`.
    fn chunked(&mut self, amt: usize) -> Result<Vec<u8>, Failure> {
        let mut amt = amt;
        let mut value = Vec::new();
        loop {
            let Body::Chunked { left, done } = self.body else {
                unreachable!()
            };
            if done {
                return Ok(value);
            }
            // `_get_chunk_left`.
            let chunk_left = match left {
                Some(n) if n > 0 => n,
                _ => {
                    if left.is_some() {
                        self.exact(2)?; // the CRLF after a chunk
                    }
                    let size = self.chunk_size()?;
                    if size == 0 {
                        self.trailer()?;
                        self.body = Body::Chunked {
                            left: None,
                            done: true,
                        };
                        return Ok(value);
                    }
                    size
                }
            };
            if amt <= chunk_left {
                value.extend(self.exact(amt)?);
                self.body = Body::Chunked {
                    left: Some(chunk_left - amt),
                    done: false,
                };
                return Ok(value);
            }
            value.extend(self.exact(chunk_left)?);
            amt -= chunk_left;
            self.body = Body::Chunked {
                left: Some(0),
                done: false,
            };
        }
    }

    /// `_read_next_chunk_size`: `int(line.split(b";")[0], 16)`, else `IncompleteRead`.
    fn chunk_size(&mut self) -> Result<usize, Failure> {
        let line = self.line(MAXLINE + 1)?;
        if line.len() > MAXLINE {
            return Err(Failure::Http); // LineTooLong
        }
        let text = match line.iter().position(|&b| b == b';') {
            Some(i) => &line[..i],
            None => &line[..],
        };
        hex(text).ok_or(Failure::Http)
    }

    /// `_read_and_discard_trailer`.
    fn trailer(&mut self) -> Result<(), Failure> {
        loop {
            let line = self.line(MAXLINE + 1)?;
            if line.len() > MAXLINE {
                return Err(Failure::Http);
            }
            if line.is_empty() || line == b"\r\n" || line == b"\n" {
                return Ok(());
            }
        }
    }
}

/// Python's `int(text, 16)` for a non-negative chunk size: surrounding whitespace, an optional
/// `+` and `0x`, and single underscores between digits.
fn hex(text: &[u8]) -> Option<usize> {
    let t = text.trim_ascii();
    let t = t.strip_prefix(b"+").unwrap_or(t);
    let (t, prefixed) = match t {
        [b'0', b'x' | b'X', rest @ ..] => (rest, true),
        _ => (t, false),
    };
    let t = if prefixed {
        t.strip_prefix(b"_").unwrap_or(t)
    } else {
        t
    };
    if t.is_empty() || t[0] == b'_' || t[t.len() - 1] == b'_' || t.windows(2).any(|w| w == b"__") {
        return None;
    }
    let mut n: usize = 0;
    for &c in t {
        if c == b'_' {
            continue;
        }
        let d = (c as char).to_digit(16)? as usize;
        n = n.checked_mul(16)?.checked_add(d)?;
    }
    Some(n)
}

/// Python's `int(text)` in base 10: Unicode spaces around, a sign, Unicode decimal digits with
/// single underscores between them, at most 4300 digits. Saturates far beyond any length.
pub(crate) fn py_int(s: &str) -> Option<i128> {
    use crate::pylib::text::{digit, is_space};
    let t = s.trim_matches(is_space);
    let (negative, body) = match t.chars().next() {
        Some('-') => (true, &t[1..]),
        Some('+') => (false, &t[1..]),
        _ => (false, t),
    };
    let chars: Vec<char> = body.chars().collect();
    if chars.is_empty() || chars[0] == '_' || chars[chars.len() - 1] == '_' {
        return None;
    }
    let (mut value, mut digits, mut under) = (0i128, 0usize, false);
    for c in chars {
        if c == '_' {
            if under {
                return None;
            }
            under = true;
            continue;
        }
        under = false;
        digits += 1;
        value = value
            .saturating_mul(10)
            .saturating_add(i128::from(digit(c)?));
    }
    if digits > 4300 {
        return None;
    }
    Some(if negative { -value } else { value })
}

/// `_is_illegal_header_value`: a bare CR or LF that does not start a continuation.
fn illegal_value(v: &str) -> bool {
    let b = v.as_bytes();
    (0..b.len()).any(|i| {
        let next = b.get(i + 1).copied();
        (b[i] == b'\n' && !matches!(next, Some(b' ' | b'\t')))
            || (b[i] == b'\r' && !matches!(next, Some(b' ' | b'\t' | b'\n')))
    })
}

/// The ring provider, as ureq and the gateway client here use it. rustls 0.23.48 deprecates it
/// for lacking post-quantum key exchange; Python's OpenSSL context offers classical groups too.
#[allow(deprecated)]
fn ring() -> rustls::crypto::CryptoProvider {
    rustls::crypto::ring::default_provider()
}

fn config() -> Arc<rustls::ClientConfig> {
    let mut roots = rustls::RootCertStore::empty();
    for cert in rustls_native_certs::load_native_certs().certs {
        let _ = roots.add(cert);
    }
    let provider = Arc::new(ring());
    Arc::new(
        rustls::ClientConfig::builder_with_provider(provider)
            .with_protocol_versions(&[&rustls::version::TLS13, &rustls::version::TLS12])
            .expect("TLS 1.2 and 1.3 are supported")
            .with_root_certificates(roots)
            .with_no_client_auth(),
    )
}

/// The addresses to try for `host`: debug builds honor `MW_DEBUG_CONNECT`.
fn addresses(host: &str) -> Result<Vec<std::net::SocketAddr>, Failure> {
    #[cfg(debug_assertions)]
    if let Ok(spec) = std::env::var("MW_DEBUG_CONNECT")
        && let Some((name, addr)) = spec.split_once('=')
        && name == host
    {
        return addr.parse().map(|a| vec![a]).map_err(|_| Failure::Os);
    }
    (host, 443)
        .to_socket_addrs()
        .map(Iterator::collect)
        .map_err(|_| Failure::Os)
}

/// `HTTPSConnection(host, timeout=timeout).request("GET", target, headers=headers)` and
/// `getresponse()`.
pub fn get(
    host: &str,
    target: &str,
    headers: &[(&str, &str)],
    timeout: Duration,
) -> Result<Response, Failure> {
    // `_validate_path` and `putheader`'s checks, before connecting.
    if target.bytes().any(|b| b <= b' ' || b == 0x7f) {
        return Err(Failure::Http); // InvalidURL
    }
    if !target.is_ascii() {
        return Err(Failure::Value); // UnicodeEncodeError
    }
    for (k, v) in headers {
        // `_is_legal_header_name`: `[^:\s][^:\r\n]*` over the ASCII name.
        let legal_name = k.is_ascii()
            && !k.starts_with(|c: char| c == ':' || " \t\n\r\x0b\x0c".contains(c))
            && !k.is_empty()
            && !k.contains([':', '\r', '\n']);
        if !legal_name || illegal_value(v) || v.chars().any(|c| c as u32 > 0xff) {
            return Err(Failure::Value);
        }
    }
    let mut request =
        format!("GET {target} HTTP/1.1\r\nHost: {host}\r\nAccept-Encoding: identity\r\n");
    for (k, v) in headers {
        request.push_str(&format!("{k}: {v}\r\n"));
    }
    request.push_str("\r\n");
    // Header values are latin-1 on the wire.
    let wire: Vec<u8> = request.chars().map(|c| c as u32 as u8).collect();

    let mut tcp = None;
    for addr in addresses(host)? {
        if let Ok(s) = TcpStream::connect_timeout(&addr, timeout) {
            tcp = Some(s);
            break;
        }
    }
    let tcp = tcp.ok_or(Failure::Os)?;
    tcp.set_read_timeout(Some(timeout))
        .map_err(|_| Failure::Os)?;
    tcp.set_write_timeout(Some(timeout))
        .map_err(|_| Failure::Os)?;
    let name =
        rustls::pki_types::ServerName::try_from(host.to_string()).map_err(|_| Failure::Os)?;
    let conn = rustls::ClientConnection::new(config(), name).map_err(|_| Failure::Os)?;
    let mut stream = rustls::StreamOwned::new(conn, tcp);
    stream.write_all(&wire).map_err(|_| Failure::Os)?;
    stream.flush().map_err(|_| Failure::Os)?;

    let mut r = Response {
        status: 0,
        headers: Vec::new(),
        body: Body::Close,
        reader: BufReader::new(stream),
        eof: false,
    };
    loop {
        // `_read_status`.
        let line = r.line(MAXLINE + 1)?;
        if line.len() > MAXLINE || line.is_empty() {
            return Err(Failure::Http); // LineTooLong, RemoteDisconnected
        }
        let text: String = line.iter().map(|&b| b as char).collect();
        // `line.split(None, 2)`: Python's whitespace, which includes \x1c-\x1f.
        let mut parts = text
            .split(crate::pylib::text::is_space)
            .filter(|p| !p.is_empty());
        let (Some(version), Some(status)) = (parts.next(), parts.next()) else {
            return Err(Failure::Http);
        };
        // `begin`'s UnknownProtocol, checked here as every failure is one HTTPException.
        if !(version == "HTTP/1.0" || version == "HTTP/0.9" || version.starts_with("HTTP/1.")) {
            return Err(Failure::Http);
        }
        let status: u16 = match py_int(status) {
            Some(s) if (100..=999).contains(&s) => s as u16,
            _ => return Err(Failure::Http),
        };
        // `_read_headers`: at most 100 lines, counting the one that ends them.
        let mut raw = Vec::new();
        let mut lines = 0;
        loop {
            let h = r.line(MAXLINE + 1)?;
            if h.len() > MAXLINE {
                return Err(Failure::Http);
            }
            lines += 1;
            if lines > MAXHEADERS {
                return Err(Failure::Http);
            }
            if h.is_empty() || h == b"\r\n" || h == b"\n" {
                break;
            }
            raw.extend(h);
        }
        if status == 100 {
            continue;
        }
        r.status = status;
        r.headers = headers_of(&raw);
        break;
    }
    let chunked = r
        .first("transfer-encoding")
        .is_some_and(|t| lower(t) == "chunked");
    let length = if chunked {
        None
    } else {
        r.first("content-length")
            .and_then(py_int)
            .and_then(|n| usize::try_from(n).ok())
    };
    r.body = if chunked {
        Body::Chunked {
            left: None,
            done: false,
        }
    } else if r.status == 204 || r.status == 304 || r.status < 200 {
        Body::Length(0)
    } else {
        match length {
            Some(n) => Body::Length(n),
            None => Body::Close,
        }
    };
    Ok(r)
}

/// The header block as `email.parser` (compat32) reads it for `http.client.parse_headers`: lines
/// split at CR, LF or CRLF; the block ends at the first line that is neither `Name:`, a
/// continuation nor `From `; continuation lines join their header, a leading continuation, an
/// empty name and `From ` lines are dropped.
fn headers_of(raw: &[u8]) -> Vec<(String, String)> {
    let mut lines: Vec<String> = Vec::new();
    let mut cur = String::new();
    let mut i = 0;
    while i < raw.len() {
        let c = raw[i] as char;
        cur.push(c);
        if c == '\r' && raw.get(i + 1) == Some(&b'\n') {
            cur.push('\n');
            i += 1;
        }
        if c == '\r' || c == '\n' {
            lines.push(std::mem::take(&mut cur));
        }
        i += 1;
    }
    if !cur.is_empty() {
        lines.push(cur);
    }
    // `headerRE`: `^(From |[\041-\071\073-\176]*:|[\t ])`.
    let header = |l: &str| {
        l.starts_with("From ")
            || l.starts_with([' ', '\t'])
            || l.find(|c: char| !matches!(c as u32, 0x21..=0x39 | 0x3b..=0x7e))
                .is_some_and(|k| l[k..].starts_with(':'))
    };
    let block: Vec<&String> = lines.iter().take_while(|l| header(l)).collect();
    // `Compat32.header_source_parse`.
    let parse = |source: &[&str]| -> (String, String) {
        let (name, first) = source[0].split_once(':').unwrap_or((source[0], ""));
        let mut value = first.to_string();
        for more in &source[1..] {
            value.push_str(more);
        }
        let value = value.trim_start_matches([' ', '\t', '\r', '\n']);
        (
            name.to_string(),
            value.trim_end_matches(['\r', '\n']).to_string(),
        )
    };
    let mut out = Vec::new();
    let mut last: Option<Vec<&str>> = None;
    for line in block {
        if line.starts_with([' ', '\t']) {
            if let Some(v) = last.as_mut() {
                v.push(line);
            }
            continue;
        }
        if let Some(v) = last.take() {
            out.push(parse(&v));
        }
        if line.starts_with("From ") || line.starts_with(':') {
            continue;
        }
        last = Some(vec![line]);
    }
    if let Some(v) = last {
        out.push(parse(&v));
    }
    out
}
