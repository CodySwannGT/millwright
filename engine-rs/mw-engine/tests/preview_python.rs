//! `preview` compared with `engine/preview.py` over loopback HTTP: the same raw requests go to the
//! Python program and to the Rust port, each serving the same synthetic home, and the responses
//! must match byte for byte apart from the `Server` and `Date` headers. No request reaches the
//! container fetch (`docker exec`); that path is pending in Rust.

use mw_engine::ops::preview;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpStream;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::time::Duration;

fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..")
}

fn entry(home: &Path, args: &[&str], stdin: &str) {
    let mut p = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root().join("engine-rs/shadow/python_entry.py"))
        .arg(root().join("engine"))
        .args(args)
        .env("MW_HOME", home)
        .env("MW_SHADOW_CLOCK", "1767000000")
        .env("MW_SHADOW_SEED", "fresh")
        .current_dir(root())
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .spawn()
        .expect("python3");
    p.stdin.take().unwrap().write_all(stdin.as_bytes()).unwrap();
    assert!(p.wait().unwrap().success());
}

const SEED: &str = r#"
import os, sys, time
from pathlib import Path
sys.path.insert(0, "engine")
from core import Context
c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("environment", "e1", dict(state="ready", generation=3, container="none"))
c.put("environment", "e2", dict(state="building", generation=3, container="none"))
c.put("environment", "e3", dict(state="ready", container="none"))
c.put("worker", "w1", dict(enabled=True, generation=2))
c.put("attempt", "a1", dict(worker="w1"))
far = int(time.time()) + 3600
c.put("access", "g-ok", dict(enabled=True, expires=far, generation=2, attempt="a1"))
c.put("access", "g-old", dict(enabled=True, expires=1, generation=2, attempt="a1"))
c.put("access", "g-gen", dict(enabled=True, expires=far, generation=1, attempt="a1"))
c.put("access", "g-off", dict(enabled=False, attempt="a1"))
c.put("access", "g-noattempt", dict(enabled=True, expires=far, generation=2))
c.unlock()
c.close()
"#;

/// Send one raw request and read the whole response; Server and Date lines removed.
fn ask(port: u16, raw: &str) -> String {
    let mut s = TcpStream::connect(("127.0.0.1", port)).unwrap();
    s.set_read_timeout(Some(Duration::from_secs(10))).unwrap();
    s.write_all(raw.replace("{port}", &port.to_string()).as_bytes())
        .unwrap();
    let _ = s.shutdown(std::net::Shutdown::Write);
    let mut out = Vec::new();
    let _ = s.read_to_end(&mut out);
    String::from_utf8_lossy(&out)
        .split_inclusive("\r\n")
        .filter(|l| !l.starts_with("Server: ") && !l.starts_with("Date: "))
        .collect()
}

struct Channel(mpsc::Sender<Vec<u8>>);

impl Write for Channel {
    fn write(&mut self, b: &[u8]) -> std::io::Result<usize> {
        let _ = self.0.send(b.to_vec());
        Ok(b.len())
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

fn python_port(home: &Path, args: &[&str]) -> (std::process::Child, u16) {
    let mut p = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root().join("engine/preview.py"))
        .args(args)
        .env("MW_HOME", home)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .expect("python3");
    p.stdin.take().unwrap().write_all(b"tok\n").unwrap();
    let mut line = String::new();
    BufReader::new(p.stdout.take().unwrap())
        .read_line(&mut line)
        .unwrap();
    (p, line.trim().parse().unwrap())
}

fn rust_port(args: &[&str]) -> u16 {
    let (tx, rx) = mpsc::channel();
    let args: Vec<String> = args.iter().map(|s| s.to_string()).collect();
    std::thread::spawn(move || {
        let _ = preview::main(&root(), &args, "tok\n", &mut Channel(tx));
    });
    let text = String::from_utf8(rx.recv().unwrap()).unwrap();
    text.trim().parse().unwrap()
}

#[test]
fn preview_matches_python() {
    let dir = std::env::temp_dir().join(format!("mw-preview-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let home = dir.join("home");
    std::fs::create_dir_all(&home).unwrap();
    for d in [&dir, &home] {
        std::fs::set_permissions(d, std::os::unix::fs::PermissionsExt::from_mode(0o700)).unwrap();
    }
    entry(&home, &[], r#"{"op":"setup","schema":1,"args":{}}"#);
    entry(
        &home,
        &[],
        r#"{"op":"health","schema":1,"args":{},"request":"fresh-home"}"#,
    );
    entry(&home, &["-c", SEED], "");
    // SAFETY: the only test in this binary; set before the Rust server reads it.
    #[allow(unsafe_code)]
    unsafe {
        std::env::set_var("MW_HOME", &home);
    }
    let expires = (std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs()
        + 60)
        .to_string();
    let host = "Host: 127.0.0.1:{port}\r\n";
    let requests: Vec<String> = vec![
        format!("GET /tok HTTP/1.1\r\n{host}\r\n"),
        format!("GET //tok HTTP/1.0\r\n{host}\r\n"),
        format!("GET / HTTP/1.1\r\n{host}\r\n"),
        format!("GET /other HTTP/1.1\r\n{host}Cookie: a=b; mwe1=tok\r\n\r\n"),
        format!("GET /index.html HTTP/1.1\r\n{host}Cookie: mwe1=tokx\r\n\r\n"),
        "GET /tok HTTP/1.1\r\nHost: localhost\r\n\r\n".into(),
        format!("POST /tok HTTP/1.1\r\n{host}\r\n"),
        format!("HEAD /tok HTTP/1.0\r\n{host}\r\n"),
        "GET /tok\r\n".into(),
        "GET /tok HTTP/2.0\r\n\r\n".into(),
        "GET /tok HTTP/1.x\r\n\r\n".into(),
        "GET /tok HTTP\r\n\r\n".into(),
        "GET\r\n".into(),
        "PUT /a b HTTP/1.1\r\n\r\n".into(),
        "\r\n".into(),
        format!("GET /<b>&x HTTP/1.1\r\n{host}Cookie: mwe1=tok\r\n\r\n"),
    ];
    let cases: Vec<(Vec<&str>, Vec<String>)> = vec![
        (vec!["e1", "3", &expires, ""], requests.clone()),
        (vec!["e2", "3", &expires, ""], requests[..3].to_vec()),
        (vec!["e1", "4", &expires, ""], requests[..1].to_vec()),
        (vec!["e3", "3", &expires, ""], requests[..1].to_vec()),
        (vec!["nope", "3", &expires, ""], requests[..1].to_vec()),
        (vec!["e1", "3", &expires, "g-ok"], requests[..2].to_vec()),
        (vec!["e1", "3", &expires, "g-old"], requests[..1].to_vec()),
        (vec!["e1", "3", &expires, "g-gen"], requests[..1].to_vec()),
        (vec!["e1", "3", &expires, "g-off"], requests[..1].to_vec()),
        (
            vec!["e1", "3", &expires, "g-noattempt"],
            requests[..1].to_vec(),
        ),
        (
            vec!["e1", "3", &expires, "g-missing"],
            requests[..1].to_vec(),
        ),
        (vec!["e1", "3", "1", ""], vec![]),
    ];
    for (args, reqs) in cases {
        let (mut child, py) = python_port(&home, &args);
        let rs = rust_port(&args);
        for raw in &reqs {
            let want = ask(py, raw);
            let got = ask(rs, raw);
            assert_eq!(got, want, "{args:?} {raw:?}");
        }
        let _ = child.kill();
        let _ = child.wait();
    }
    let _ = std::fs::remove_dir_all(&dir);
}
