//! `millwright metrics page`: sign one independently verified, bounded batch of outcome evidence
//! for `millwright metrics import`. A port of `scripts/evidence_page.py` (#234 step 4), which now
//! only runs this command. No network, controller or home access.
//!
//! Options are spelled in full (the script's argparse also took abbreviations). Every failure
//! after parsing prints the script's usage and one fixed message, as the script did; a usage
//! error prints the usage and a message that names no argument.

use crate::argparse::{Arg, Kind, Parsed, Parser};
use crate::pyj::{self, J, Num, Options, dict, s};
use mw_engine::ops::{github_app, outcome_evidence};
use std::io::{Read, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::process::Command;
use std::time::Duration;

const PROG: &str = "millwright metrics page";
const FAILED: &str = "Check the private key, page chain and evidence fields";

fn parser() -> Parser {
    let text =
        |flag: &'static str, dest: &'static str, metavar: &'static str, required: bool| Arg {
            dest,
            flag,
            metavar,
            kind: Kind::Text,
            required,
            help: "",
        };
    Parser {
        prog: PROG,
        description: "Sign one independently verified, bounded batch. No network or controller access.",
        args: vec![
            text("--key", "key", "KEY", true),
            text("--project", "project", "PROJECT", true),
            text("--producer", "producer", "PRODUCER", true),
            text("--recipient", "recipient", "RECIPIENT", true),
            // `type=int`, read here from the text so a large value stays exact.
            text("--sequence", "sequence", "SEQUENCE", true),
            text("--prior", "prior", "PRIOR", false),
            Arg {
                dest: "complete",
                flag: "--complete",
                metavar: "",
                kind: Kind::Flag,
                required: false,
                help: "",
            },
        ],
        exclusive: &[],
    }
}

/// `parser.error(message)`: the usage and the message on standard error, exit status 2.
pub(crate) fn usage_error(p: &Parser, message: &str) -> i32 {
    let help = p.help();
    let usage = help.split("\n\n").next().unwrap_or_default();
    let _ = write!(std::io::stderr(), "{usage}\n{}: error: {message}\n", p.prog);
    2
}

/// Python's `int(text)` as the exact integer it prints: `None` where `int` raises.
pub(crate) fn exact_int(text: &str) -> Option<J> {
    crate::argparse::py_int(text)?;
    let mut digits = String::new();
    let mut negative = false;
    for ch in text.chars() {
        if let Some(d) = mw_engine::pylib::text::digit(ch) {
            digits.push(char::from(b'0' + d as u8));
        } else if ch == '-' {
            negative = true;
        }
    }
    let digits = digits.trim_start_matches('0');
    Some(J::Int(if digits.is_empty() {
        Num {
            neg: false,
            digits: "0".into(),
            exp: 0,
        }
    } else {
        let trimmed = digits.trim_end_matches('0');
        Num {
            neg: negative,
            digits: trimmed.into(),
            exp: (digits.len() - trimmed.len()) as i128,
        }
    }))
}

/// Run `millwright metrics page ARGS`: the exit status.
pub fn main(argv: &[String]) -> i32 {
    let p = parser();
    let v = match p.parse(argv) {
        Ok(Parsed::Help(h)) => {
            print!("{h}");
            return 0;
        }
        Ok(Parsed::Values(v)) => v,
        Err(_) => return usage_error(&p, "the arguments are invalid; see --help"),
    };
    let text = |k: &str| Parsed::text(&v, k);
    let sequence = text("sequence").and_then(|t| exact_int(&t));
    let (Some(key), Some(project), Some(producer), Some(recipient), Some(sequence)) = (
        text("key"),
        text("project"),
        text("producer"),
        text("recipient"),
        sequence,
    ) else {
        return usage_error(&p, "the arguments are invalid; see --help");
    };
    let mut raw = Vec::new();
    let read = std::io::stdin().lock().take(262145).read_to_end(&mut raw);
    let signed = read.ok().and_then(|_| {
        page(
            &crate::session::pure_path(&key),
            &project,
            &producer,
            &recipient,
            sequence,
            text("prior"),
            &raw,
            Parsed::flag(&v, "complete"),
        )
    });
    match signed {
        Some(out) => {
            println!("{out}");
            0
        }
        None => usage_error(&p, FAILED),
    }
}

/// `page(...)` and its canonical output, or `None` for any failure the script turns into
/// `parser.error`.
#[allow(clippy::too_many_arguments)]
fn page(
    key: &str,
    project: &str,
    producer: &str,
    recipient: &str,
    sequence: J,
    prior: Option<String>,
    raw: &[u8],
    complete: bool,
) -> Option<String> {
    if raw.len() > 262144 {
        return None; // oversize_batch
    }
    let unique = Options {
        unique_keys: true,
        ..Options::default()
    };
    let events = pyj::loads_bytes(raw, unique)?;
    // private_observer_key_required
    let resolved = github_app::realpath(key).ok()?;
    let meta = std::fs::metadata(key).ok()?;
    // SAFETY: getuid has no preconditions.
    #[allow(unsafe_code)]
    let uid = unsafe { libc::getuid() };
    if !(key.starts_with('/')
        && resolved == key
        && meta.is_file()
        && meta.uid() == uid
        && meta.nlink() == 1
        && meta.mode() & 0o077 == 0)
    {
        return None;
    }
    // invalid_chain: `(sequence == 1 and prior is None) or (sequence > 1 and fingerprint(prior))`.
    let J::Int(n) = &sequence else { return None };
    let one = !n.neg && n.digits == "1" && n.exp == 0;
    let above = !n.neg && n.digits != "0" && !one;
    let hex = |p: &str| {
        p.len() == 64
            && p.bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    };
    let chained = (one && prior.is_none()) || (above && prior.as_deref().is_some_and(hex));
    if !chained {
        return None;
    }
    // invalid_batch, then each event as the controller will parse it.
    let J::List(items) = &events else { return None };
    if items.len() > 100 {
        return None;
    }
    let stamp = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .ok()?
        .as_secs() as i64;
    for item in items {
        // Every event the schema accepts holds only values serde holds; any other fails it in
        // Python too.
        let value: serde_json::Value = serde_json::from_str(&pyj::encode(item).ok()?).ok()?;
        outcome_evidence::parse(&value, &serde_json::json!(stamp)).ok()?;
    }
    for id in [project, producer, recipient] {
        mw_store::safe(id).ok()?;
    }
    let body = dict(vec![
        ("schema", pyj::int(1)),
        ("project", s(project)),
        ("source", s("evidence")),
        ("producer", s(producer)),
        ("recipient", s(recipient)),
        ("sequence", sequence.clone()),
        ("prior", prior.as_deref().map_or(J::Null, s)),
        ("at", pyj::int(stamp)),
        ("complete", J::Bool(complete)),
        ("events", events),
    ]);
    let message = pyj::encode(&body).ok()?;
    let signature = sign(key, message.as_bytes())?;
    let envelope = dict(vec![("payload", body), ("signature", s(&signature))]);
    pyj::encode(&dict(vec![("project", s(project)), ("envelope", envelope)])).ok()
}

/// `metric_exchange.sign_key`: `openssl pkeyutl -sign -rawin` over the message in a private
/// temporary file, base64 of the signature.
pub(crate) fn sign(key: &str, message: &[u8]) -> Option<String> {
    let mut token = [0u8; 12];
    std::fs::File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(&mut token))
        .ok()?;
    let name: String = token.iter().map(|b| format!("{b:02x}")).collect();
    let path = std::env::temp_dir().join(format!("tmp{name}"));
    let written = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&path)
        .and_then(|mut f| f.write_all(message));
    let result = written.ok().and_then(|()| {
        let mut cmd = Command::new("openssl");
        cmd.args(["pkeyutl", "-sign", "-rawin", "-inkey", key, "-in"])
            .arg(&path);
        check_output(cmd, Duration::from_secs(5))
    });
    let _ = std::fs::remove_file(&path);
    result.map(|out| mw_engine::ops::replay_bundle::b64encode(&out))
}

/// `subprocess.check_output(cmd, timeout=...)`: standard output on success. Standard input and
/// error stay the caller's; a timeout kills the child.
pub(crate) fn check_output(mut cmd: Command, timeout: Duration) -> Option<Vec<u8>> {
    let deadline = std::time::Instant::now() + timeout;
    let mut child = cmd.stdout(std::process::Stdio::piped()).spawn().ok()?;
    let mut stdout = child.stdout.take()?;
    let reader = std::thread::spawn(move || {
        let mut v = Vec::new();
        let _ = stdout.read_to_end(&mut v);
        v
    });
    loop {
        match child.try_wait() {
            Ok(Some(status)) => {
                let out = reader.join().ok()?;
                return status.success().then_some(out);
            }
            Ok(None) if std::time::Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(10));
            }
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
        }
    }
}
