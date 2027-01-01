//! `millwright --host ALIAS preview` and its loopback service against a fake `ssh` first on PATH.
//! Every scenario also runs against the Python original (`engine/ops_tunnel.py`) when that file
//! and Python 3.14 (the reference interpreter) are present, and the responses must match once the
//! `Server` and `Date` headers and the random cookie are normalised.
use serde_json::{Value, json};
use std::{
    fs,
    io::{BufRead, BufReader, Read, Write},
    net::{Shutdown, TcpStream},
    os::unix::fs::PermissionsExt,
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

const TOKEN: &str = "0123456789abcdef0123456789abcdef";
const REMOTE: &str = "mwE1=0123456789abcdef0123456789abcdef";
const BIN: &str = env!("CARGO_BIN_EXE_millwright");
const PYTHON: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/engine/ops_tunnel.py");
const FAKE_SSH: &str = r#"#!/bin/sh
d="$FAKE_SSH_DIR"
cat > "$d/stdin"
printf '%s\n' "$@" > "$d/argv"
case "$*" in
  *" millwright rpc")
    printf '{"ok":true,"schema":1,"result":{"url":"http://127.0.0.1:4567/%s","expires":%s}}' "$FAKE_TOKEN" "$(cat "$d/expires")"
    exit 0;;
esac
if grep -q "^GET /$FAKE_TOKEN " "$d/stdin"; then
  if [ -e "$d/noauth" ]; then printf 'HTTP/1.0 403 Forbidden\r\n\r\n'; exit 0; fi
  printf 'HTTP/1.0 303 See Other\r\nLocation: /\r\nset-cookie: mwE1=%s; Path=/; HttpOnly\r\n\r\n' "$FAKE_TOKEN"
  exit 0
fi
case "$(cat "$d/mode")" in
  ok) printf 'HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\nX-Fake: 1\r\n\r\nhello from host';;
  junk) printf 'not http';;
  *) printf 'HTTP/1.0 200 OK\r\n\r\npartial'; exit 255;;
esac
"#;

fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs_f64()
}

/// A private directory holding the fake `ssh` and what it last received.
fn fake(name: &str) -> PathBuf {
    let dir = Path::new(env!("CARGO_TARGET_TMPDIR")).join(format!("preview-{name}"));
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(&dir).unwrap();
    fs::write(dir.join("ssh"), FAKE_SSH).unwrap();
    fs::set_permissions(dir.join("ssh"), fs::Permissions::from_mode(0o755)).unwrap();
    fs::write(dir.join("mode"), "ok").unwrap();
    dir
}

fn with_fake(cmd: &mut Command, dir: &Path) {
    let path = std::env::var("PATH").unwrap_or_default();
    cmd.env("PATH", format!("{}:{path}", dir.display()))
        .env("FAKE_SSH_DIR", dir)
        .env("FAKE_TOKEN", TOKEN);
}

fn python314() -> bool {
    Path::new(PYTHON).exists()
        && Command::new("python3")
            .args([
                "-I",
                "-c",
                "import sys; print(sys.version_info[:2] == (3, 14))",
            ])
            .output()
            .is_ok_and(|o| o.stdout == b"True\n")
}

struct Server {
    child: Child,
    port: u16,
}

impl Drop for Server {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn spawn(mut cmd: Command, dir: &Path, answer: &Value) -> Server {
    with_fake(&mut cmd, dir);
    let mut child = cmd
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    writeln!(child.stdin.take().unwrap(), "{answer}").unwrap();
    let mut line = String::new();
    BufReader::new(child.stdout.take().unwrap())
        .read_line(&mut line)
        .unwrap();
    let port = line
        .trim()
        .parse()
        .unwrap_or_else(|_| panic!("port {line:?}"));
    Server { child, port }
}

fn rust_serve(dir: &Path, answer: &Value) -> Server {
    let mut cmd = Command::new(BIN);
    cmd.args(["__preview-serve", "fakehost"]);
    spawn(cmd, dir, answer)
}

fn python_serve(dir: &Path, answer: &Value) -> Server {
    let mut cmd = Command::new("python3");
    cmd.args(["-I", "-B", PYTHON, "fakehost", "serve"]);
    spawn(cmd, dir, answer)
}

fn http(port: u16, raw: &[u8]) -> Vec<u8> {
    let mut s = TcpStream::connect(("127.0.0.1", port)).unwrap();
    s.set_read_timeout(Some(Duration::from_secs(30))).unwrap();
    s.write_all(raw).unwrap();
    let _ = s.shutdown(Shutdown::Write);
    let mut out = Vec::new();
    let _ = s.read_to_end(&mut out);
    out
}

fn is_cookie(c: &str) -> bool {
    let hex =
        |s: &str, n| s.len() == n && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'));
    c.strip_prefix("mw")
        .and_then(|c| c.split_once('='))
        .is_some_and(|(a, b)| hex(a, 32) && hex(b, 64))
}

/// Drop `Server` and `Date`, check and mask the random cookie. Returns (response, cookie).
fn normalise(raw: &[u8]) -> (String, Option<String>) {
    let text = String::from_utf8_lossy(raw).into_owned();
    let Some((head, body)) = text
        .starts_with("HTTP/1.0 ")
        .then(|| text.split_once("\r\n\r\n"))
        .flatten()
    else {
        return (text, None);
    };
    let mut cookie = None;
    let mut lines = vec![];
    for line in head.split("\r\n") {
        if line.starts_with("Server: ") || line.starts_with("Date: ") {
            continue;
        }
        if let Some(rest) = line.strip_prefix("Set-Cookie: ") {
            let (value, attrs) = rest.split_once("; ").unwrap();
            assert!(is_cookie(value), "{value}");
            assert_eq!(attrs, "Path=/; HttpOnly; SameSite=Strict");
            cookie = Some(value.to_owned());
            lines.push(format!("Set-Cookie: <cookie>; {attrs}"));
            continue;
        }
        lines.push(line.to_owned());
    }
    (format!("{}\r\n\r\n{body}", lines.join("\r\n")), cookie)
}

struct Outcome {
    name: &'static str,
    response: String,
    received: Option<(String, String)>,
}

/// Run every scenario against one server; returns normalised responses and what ssh received.
fn scenarios(server: &Server, dir: &Path) -> Vec<Outcome> {
    let port = server.port;
    let host = format!("Host: 127.0.0.1:{port}\r\n");
    let mut outcomes = vec![];
    let mut cookie = String::new();
    let mut run = |name, mode: &str, request: String, cookie: &mut String| {
        fs::write(dir.join("mode"), mode).unwrap();
        let _ = fs::remove_file(dir.join("stdin"));
        let (response, set) = normalise(&http(port, request.as_bytes()));
        if let Some(set) = set {
            *cookie = set;
        }
        let received = fs::read_to_string(dir.join("stdin"))
            .ok()
            .map(|stdin| (stdin, fs::read_to_string(dir.join("argv")).unwrap()));
        outcomes.push(Outcome {
            name,
            response,
            received,
        });
    };
    let wrong_host = "GET / HTTP/1.1\r\nHost: localhost:1\r\n\r\n".to_string();
    run("wrong host", "ok", wrong_host, &mut cookie);
    run(
        "missing host",
        "ok",
        "GET / HTTP/1.1\r\n\r\n".into(),
        &mut cookie,
    );
    let spaced = format!("GET / HTTP/1.1\r\nHost: 127.0.0.1:{port} \r\n\r\n");
    run("host with trailing space", "ok", spaced, &mut cookie);
    let token = format!("GET /{TOKEN} HTTP/1.1\r\n{host}\r\n");
    run("token redirect", "ok", token, &mut cookie);
    assert!(is_cookie(&cookie));
    let double = format!("GET //{TOKEN} HTTP/1.1\r\n{host}\r\n");
    run("token after //", "ok", double, &mut cookie);
    let with = format!("{host}cookie: a=b; {cookie}; c=d\r\n\r\n");
    run(
        "missing cookie",
        "ok",
        format!("GET / HTTP/1.1\r\n{host}\r\n"),
        &mut cookie,
    );
    let other = format!("GET / HTTP/1.1\r\n{host}Cookie: {REMOTE}\r\n\r\n");
    run("only another cookie", "ok", other, &mut cookie);
    let semicolon = format!("GET / HTTP/1.1\r\n{host}Cookie: {cookie};\r\n\r\n");
    run("cookie not split by '; '", "ok", semicolon, &mut cookie);
    run(
        "unknown path",
        "ok",
        format!("GET /x HTTP/1.1\r\n{with}"),
        &mut cookie,
    );
    run(
        "query string",
        "ok",
        format!("GET /?a=1 HTTP/1.1\r\n{with}"),
        &mut cookie,
    );
    run(
        "ssh failure",
        "fail",
        format!("GET /health HTTP/1.1\r\n{with}"),
        &mut cookie,
    );
    run(
        "non-HTTP reply",
        "junk",
        format!("GET / HTTP/1.1\r\n{with}"),
        &mut cookie,
    );
    let index = format!("GET /index.html HTTP/1.1\r\n{with}");
    run("success passthrough", "ok", index, &mut cookie);
    let js = format!("GET /millwright.js HTTP/1.0\r\n{with}");
    run("script passthrough", "ok", js, &mut cookie);
    run(
        "POST",
        "ok",
        format!("POST / HTTP/1.1\r\n{with}"),
        &mut cookie,
    );
    run(
        "HEAD",
        "ok",
        format!("HEAD / HTTP/1.1\r\n{with}"),
        &mut cookie,
    );
    run("HTTP/0.9 GET", "ok", "GET /\r\n".into(), &mut cookie);
    let v09 = format!("GET /{TOKEN} HTTP/0.9\r\n{host}\r\n");
    run("HTTP/0.9 version token", "ok", v09, &mut cookie);
    run("bad syntax", "ok", "FOO\r\n".into(), &mut cookie);
    run("bad version", "ok", "GET / HTTP/x\r\n".into(), &mut cookie);
    run("HTTP/2.0", "ok", "GET / HTTP/2.0\r\n".into(), &mut cookie);
    let words = "GET / x HTTP/1.1\r\n\r\n".to_string();
    run("four words", "ok", words, &mut cookie);
    let many = format!("GET / HTTP/1.1\r\n{}\r\n", "A: b\r\n".repeat(100));
    run("too many headers", "ok", many, &mut cookie);
    run("empty connection", "ok", String::new(), &mut cookie);
    outcomes
}

fn answer(expires: f64) -> Value {
    json!({"url": format!("http://127.0.0.1:4567/{TOKEN}"), "expires": expires, "cookie": REMOTE})
}

#[test]
fn serve_matches_python() {
    let dir = fake("serve");
    let rust = rust_serve(&dir, &answer(now() + 300.0));
    let outcomes = scenarios(&rust, &dir);
    let status = |name: &str| {
        let o = outcomes.iter().find(|o| o.name == name).unwrap();
        o.response.lines().next().unwrap_or("").to_owned()
    };
    for (name, want) in [
        ("wrong host", "HTTP/1.0 403 Forbidden"),
        ("missing host", "HTTP/1.0 403 Forbidden"),
        ("host with trailing space", "HTTP/1.0 403 Forbidden"),
        ("token redirect", "HTTP/1.0 303 See Other"),
        ("token after //", "HTTP/1.0 303 See Other"),
        ("missing cookie", "HTTP/1.0 403 Forbidden"),
        ("only another cookie", "HTTP/1.0 403 Forbidden"),
        ("cookie not split by '; '", "HTTP/1.0 403 Forbidden"),
        ("unknown path", "HTTP/1.0 404 Not Found"),
        ("query string", "HTTP/1.0 404 Not Found"),
        ("ssh failure", "HTTP/1.0 502 Bad Gateway"),
        ("non-HTTP reply", "HTTP/1.0 410 Gone"),
        ("success passthrough", "HTTP/1.0 200 OK"),
        ("POST", "HTTP/1.0 501 Unsupported method ('POST')"),
        ("HEAD", "HTTP/1.0 501 Unsupported method ('HEAD')"),
        ("HTTP/0.9 GET", "<!DOCTYPE HTML>"),
        ("HTTP/0.9 version token", ""),
        ("bad syntax", "<!DOCTYPE HTML>"),
        ("HTTP/2.0", "<!DOCTYPE HTML>"),
        (
            "four words",
            "HTTP/1.0 400 Bad request syntax ('GET / x HTTP/1.1')",
        ),
        ("too many headers", "HTTP/1.0 431 Too many headers"),
        ("empty connection", ""),
    ] {
        assert_eq!(status(name), want, "{name}");
    }
    let redirect = outcomes
        .iter()
        .find(|o| o.name == "token redirect")
        .unwrap();
    assert_eq!(
        redirect.response,
        "HTTP/1.0 303 See Other\r\nLocation: /\r\nReferrer-Policy: no-referrer\r\nSet-Cookie: <cookie>; Path=/; HttpOnly; SameSite=Strict\r\n\r\n"
    );
    let forbidden = outcomes
        .iter()
        .find(|o| o.name == "missing cookie")
        .unwrap();
    assert!(forbidden.response.starts_with(
        "HTTP/1.0 403 Forbidden\r\nConnection: close\r\nContent-Type: text/html;charset=utf-8\r\nContent-Length: "
    ));
    let raw = http(
        rust.port,
        format!(
            "GET /{TOKEN} HTTP/1.0\r\nHost: 127.0.0.1:{}\r\n\r\n",
            rust.port
        )
        .as_bytes(),
    );
    assert!(String::from_utf8_lossy(&raw).contains("\r\nDate: "));
    // Only proxied GETs reach ssh: one fresh channel each, with exactly these bytes.
    for o in &outcomes {
        let proxied = [
            "ssh failure",
            "non-HTTP reply",
            "success passthrough",
            "script passthrough",
        ];
        assert_eq!(
            o.received.is_some(),
            proxied.contains(&o.name),
            "{}",
            o.name
        );
    }
    let ok = outcomes
        .iter()
        .find(|o| o.name == "success passthrough")
        .unwrap();
    assert_eq!(
        ok.response,
        "HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\nX-Fake: 1\r\n\r\nhello from host"
    );
    let (stdin, argv) = ok.received.clone().unwrap();
    assert_eq!(
        stdin,
        format!(
            "GET /index.html HTTP/1.0\r\nHost: 127.0.0.1:4567\r\nCookie: {REMOTE}\r\nConnection: close\r\n\r\n"
        )
    );
    assert_eq!(
        argv,
        "-T\n-oBatchMode=yes\n-oStrictHostKeyChecking=yes\n-oClearAllForwardings=yes\n-W\n127.0.0.1:4567\nfakehost\n"
    );

    if !python314() {
        eprintln!("SKIP python comparison: needs python3.14 and {PYTHON}");
        return;
    }
    let dir = fake("serve-python");
    let python = python_serve(&dir, &answer(now() + 300.0));
    let reference = scenarios(&python, &dir);
    assert_eq!(reference.len(), outcomes.len());
    for (r, p) in outcomes.iter().zip(&reference) {
        eprintln!(
            "{:<26} rust={:?} python={:?}",
            r.name,
            r.response.lines().next().unwrap_or(""),
            p.response.lines().next().unwrap_or("")
        );
        assert_eq!(r.response, p.response, "{}", r.name);
        assert_eq!(r.received, p.received, "{}", r.name);
    }
}

#[test]
fn serve_stops_at_expiry_and_refuses_bad_input() {
    let dir = fake("expiry");
    let mut server = rust_serve(&dir, &answer(now() + 2.0));
    let started = Instant::now();
    let status = loop {
        if let Some(status) = server.child.try_wait().unwrap() {
            break status;
        }
        assert!(started.elapsed() < Duration::from_secs(10), "still serving");
        std::thread::sleep(Duration::from_millis(50));
    };
    assert!(status.success());
    assert!(TcpStream::connect(("127.0.0.1", server.port)).is_err());

    let refuse = |args: &[&str], stdin: &str| {
        let mut cmd = Command::new(BIN);
        with_fake(&mut cmd, &dir);
        let mut child = cmd
            .args(args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        // The helper may refuse before reading its input.
        let _ = child.stdin.take().unwrap().write_all(stdin.as_bytes());
        let out = child.wait_with_output().unwrap();
        assert_eq!(out.status.code(), Some(2), "{args:?} {stdin}");
        assert!(out.stdout.is_empty());
        String::from_utf8(out.stderr).unwrap()
    };
    let good = answer(now() + 60.0).to_string();
    assert_eq!(refuse(&["__preview-serve"], &good), "internal command\n");
    assert_eq!(
        refuse(&["__preview-serve", "a", "b"], &good),
        "internal command\n"
    );
    assert_eq!(
        refuse(&["__preview-serve", "x"], ""),
        "invalid host preview reply\n"
    );
    assert_eq!(
        refuse(&["__preview-serve", "x"], "{}"),
        "invalid host preview reply\n"
    );
    let expired = answer(now() - 1.0).to_string();
    assert_eq!(
        refuse(&["__preview-serve", "x"], &expired),
        "invalid host preview reply\n"
    );
    let no_cookie =
        json!({"url": format!("http://127.0.0.1:4567/{TOKEN}"), "expires": now() + 60.0});
    assert_eq!(
        refuse(&["__preview-serve", "x"], &no_cookie.to_string()),
        "invalid host preview reply\n"
    );
    assert_eq!(refuse(&["__preview-serve", "-x"], &good), "invalid alias\n");
}

fn cli_preview(dir: &Path, expires: u64) -> (Option<i32>, Value) {
    fs::write(dir.join("expires"), expires.to_string()).unwrap();
    let mut cmd = Command::new(BIN);
    with_fake(&mut cmd, dir);
    let out = cmd
        .args([
            "--host",
            "fakehost",
            "preview",
            "--environment",
            "e1",
            "--generation",
            "1",
        ])
        .stdin(Stdio::null())
        .output()
        .unwrap();
    (
        out.status.code(),
        serde_json::from_slice(&out.stdout).unwrap(),
    )
}

#[test]
fn cli_preview_exchanges_once_and_serves_detached() {
    let dir = fake("start");
    let expires = now() as u64 + 20;
    let (code, out) = cli_preview(&dir, expires);
    assert_eq!(code, Some(0), "{out}");
    let result = &out["result"];
    assert_eq!(result.as_object().unwrap().len(), 2, "{result}");
    assert_eq!(result["expires"], json!(expires));
    let url = result["url"].as_str().unwrap();
    let (port, token) = url
        .strip_prefix("http://127.0.0.1:")
        .and_then(|u| u.split_once('/'))
        .unwrap();
    assert_eq!(token, TOKEN);
    // The last ssh call was the one capability exchange.
    assert_eq!(
        fs::read_to_string(dir.join("stdin")).unwrap(),
        format!("GET /{TOKEN} HTTP/1.0\r\nHost: 127.0.0.1:4567\r\nConnection: close\r\n\r\n")
    );
    assert_eq!(
        fs::read_to_string(dir.join("argv")).unwrap(),
        "-T\n-oBatchMode=yes\n-oStrictHostKeyChecking=yes\n-oClearAllForwardings=yes\n-W\n127.0.0.1:4567\nfakehost\n"
    );
    let port: u16 = port.parse().unwrap();
    let host = format!("Host: 127.0.0.1:{port}\r\n");
    let (redirect, cookie) = normalise(&http(
        port,
        format!("GET /{TOKEN} HTTP/1.1\r\n{host}\r\n").as_bytes(),
    ));
    assert!(
        redirect.starts_with("HTTP/1.0 303 See Other\r\n"),
        "{redirect}"
    );
    let cookie = cookie.unwrap();
    let page = http(
        port,
        format!("GET /health HTTP/1.1\r\n{host}Cookie: {cookie}\r\n\r\n").as_bytes(),
    );
    assert_eq!(
        String::from_utf8(page).unwrap(),
        "HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\nX-Fake: 1\r\n\r\nhello from host"
    );
    assert_eq!(
        fs::read_to_string(dir.join("stdin")).unwrap(),
        format!(
            "GET /health HTTP/1.0\r\nHost: 127.0.0.1:4567\r\nCookie: {REMOTE}\r\nConnection: close\r\n\r\n"
        )
    );

    if python314() {
        // The Python original returns the same answer for the same host reply.
        let dir = fake("start-python");
        let mut cmd = Command::new("python3");
        cmd.args(["-I", "-B", PYTHON, "fakehost", "start"]);
        with_fake(&mut cmd, &dir);
        let mut child = cmd
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let reply = json!({"url": format!("http://127.0.0.1:4567/{TOKEN}"), "expires": expires});
        writeln!(child.stdin.take().unwrap(), "{reply}").unwrap();
        let python: Value =
            serde_json::from_slice(&child.wait_with_output().unwrap().stdout).unwrap();
        let mask = |v: &Value| {
            let mut v = v.clone();
            let url = v["url"].as_str().unwrap();
            v["url"] = json!(format!(
                "{}/{}",
                &url[..17],
                url.rsplit('/').next().unwrap()
            ));
            v
        };
        assert_eq!(mask(&python), mask(result));
    } else {
        eprintln!("SKIP python comparison: needs python3.14 and {PYTHON}");
    }
}

#[test]
fn cli_preview_failures_are_transport_errors() {
    let dir = fake("start-fail");
    let (code, out) = cli_preview(&dir, now() as u64 - 5);
    assert_eq!(code, Some(2));
    assert_eq!(out["reason"], "transport");
    assert_eq!(out["message"], "invalid host preview reply");
    fs::write(dir.join("noauth"), "").unwrap();
    let (code, out) = cli_preview(&dir, now() as u64 + 60);
    assert_eq!(code, Some(2));
    assert_eq!(out["message"], "host did not authorize preview");
}
