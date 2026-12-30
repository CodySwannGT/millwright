//! `metric_exchange` across engines, where the shadow fixtures cannot compare: a key `identity`
//! creates is random, so Rust creates it on one home and Python must accept it, and a page Rust
//! signs must verify and import in Python on another controller. Synthetic homes only; no network.

use serde_json::{Value, json};
use std::io::Write;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

fn repo() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..")
}

struct Dir(PathBuf);

impl Drop for Dir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// The Python controller on `home`, with the real clock.
fn python(home: &Path, q: &Value) -> Value {
    let mut p = Command::new("python3")
        .args(["-I", "-B"])
        .arg(repo().join("engine/controller.py"))
        .env("MW_HOME", home)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .expect("python3");
    p.stdin
        .take()
        .unwrap()
        .write_all(q.to_string().as_bytes())
        .unwrap();
    let out = p.wait_with_output().unwrap();
    serde_json::from_slice(&out.stdout).expect("controller response")
}

fn rust(home: &Path, q: &Value) -> Value {
    mw_engine::invoke(q, &repo(), home, false).expect("served by Rust")
}

fn request(op: &str, args: Value) -> Value {
    json!({"op": op, "schema": 1, "args": args})
}

/// A fresh home made by the Python engine, with one project.
fn fresh(dir: &Path, name: &str) -> PathBuf {
    let home = dir.join(name);
    std::fs::create_dir_all(&home).unwrap();
    std::fs::set_permissions(&home, std::fs::Permissions::from_mode(0o700)).unwrap();
    let home = home.canonicalize().unwrap();
    python(&home, &request("setup", json!({})));
    // One write, so the writer fence and record exist as on a used home.
    python(
        &home,
        &json!({"op": "health", "schema": 1, "args": {}, "request": "fresh-home"}),
    );
    let seed = format!(
        "import sys; sys.path.insert(0, {engine:?})\nfrom pathlib import Path\nfrom core import Context\n\
         c = Context(Path({home:?}), 'seed')\n\
         c.put('project', 'demo', dict(project='demo', branch='main', policy={{}}))\nc.commit(); c.unlock(); c.close()\n",
        engine = repo().join("engine").to_str().unwrap(),
        home = home.to_str().unwrap(),
    );
    let ok = Command::new("python3")
        .args(["-I", "-B", "-c", &seed])
        .status()
        .unwrap()
        .success();
    assert!(ok, "seed");
    home
}

#[test]
fn rust_keys_and_pages_are_accepted_by_python() {
    let dir = Dir(std::env::temp_dir().join(format!("mw-exchange-{}", std::process::id())));
    std::fs::create_dir_all(&dir.0).unwrap();
    std::fs::set_permissions(&dir.0, std::fs::Permissions::from_mode(0o700)).unwrap();
    let (producer, client) = (fresh(&dir.0, "producer"), fresh(&dir.0, "client"));

    // Rust creates the observation key and pins it; Python reads the same identity back.
    let made = rust(&producer, &request("metrics.identity", json!({})));
    assert_eq!(made["ok"], json!(true), "{made}");
    let key = producer.join("keys/observations.pem");
    let mode = std::fs::metadata(&key).unwrap().permissions().mode();
    assert_eq!(mode & 0o777, 0o600);
    let read = python(&producer, &request("metrics.identity", json!({})));
    assert_eq!(read["ok"], json!(true), "{read}");
    assert_eq!(read["result"], made["result"]);
    let again = rust(&producer, &request("metrics.identity", json!({})));
    assert_eq!(again["result"], made["result"]);

    // The client trusts the producer; Rust grants and signs a page; Python verifies and imports it.
    let instance = |home: &Path| {
        python(
            home,
            &request("record", json!({"kind": "system", "id": "instance"})),
        )["result"]["uuid"]
            .clone()
    };
    let (producer_id, client_id) = (instance(&producer), instance(&client));
    let trusted = python(
        &client,
        &request(
            "metrics.trust",
            json!({"project": "demo", "producer": producer_id, "public": made["result"]["public"],
                   "metrics": ["intervention.minutes"], "expected": 0}),
        ),
    );
    assert_eq!(trusted["ok"], json!(true), "{trusted}");
    let shared = rust(
        &producer,
        &request(
            "metrics.share",
            json!({"project": "demo", "recipient": client_id,
                   "metrics": ["intervention.minutes"], "expected": 0}),
        ),
    );
    assert_eq!(shared["ok"], json!(true), "{shared}");
    let page = rust(
        &producer,
        &request(
            "metrics.export",
            json!({"project": "demo", "recipient": client_id}),
        ),
    );
    assert_eq!(page["ok"], json!(true), "{page}");
    let imported = python(
        &client,
        &request(
            "metrics.import",
            json!({"project": "demo", "envelope": page["result"]}),
        ),
    );
    assert_eq!(imported["ok"], json!(true), "{imported}");
    assert_eq!(imported["result"]["sequence"], json!(1));

    // A changed payload no longer verifies in Rust either.
    let mut forged = page["result"].clone();
    forged["payload"]["sequence"] = json!(2);
    let refused = rust(
        &client,
        &request(
            "metrics.import",
            json!({"project": "demo", "envelope": forged}),
        ),
    );
    assert_eq!(refused["reason"], json!("invalid_signature"), "{refused}");
}
