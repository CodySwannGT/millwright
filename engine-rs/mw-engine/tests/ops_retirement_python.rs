//! `engine/ops_retirement.py` compared with Python. The command (`__main__`) runs on twin
//! scenario directories built by the same Python script (homes, exports, manifests, pinned
//! policies and custody receipts; synthetic files only): Python's command on one, `main` on the
//! other, then the output, exit status and every remaining path are compared. The manifests hold
//! each twin's own inode numbers and paths, so each twin's manifest digest reads `<manifest>`.
//!
//! The helpers `ops` calls (`plan`, `check_scope`, `seal`, `custody`) run on one Python-made home,
//! Python first and Rust second, each removing what it wrote, so both see the same inodes.
//!
//! One test function, so this process sets MW_SHADOW_CLOCK once before any thread reads it.

use mw_engine::ops::ops_retirement as retirement;
use mw_store::{Error, FALLBACK, Open, Store};
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

const CLOCK: &str = "1767000000";

fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../..")
        .canonicalize()
        .unwrap()
}

fn python(args: &[&str], home: Option<&Path>) -> (String, i32) {
    let mut cmd = Command::new("python3");
    cmd.args(["-I", "-B"])
        .arg(root().join("engine-rs/shadow/python_entry.py"))
        .arg(root().join("engine"))
        .args(args)
        .env("MW_SHADOW_CLOCK", CLOCK)
        .env("MW_SHADOW_SEED", "retirement")
        .env_remove("COLUMNS")
        .env_remove("FORCE_COLOR")
        .env_remove("PYTHON_COLORS")
        .current_dir(root())
        .stderr(Stdio::null());
    if let Some(h) = home {
        cmd.env("MW_HOME", h);
    }
    let out = cmd.output().expect("python3");
    (
        String::from_utf8(out.stdout).unwrap(),
        out.status.code().unwrap_or(-1),
    )
}

/// Builds one scenario in `argv[1]` and prints the command's arguments and the manifest digest.
const BUILD: &str = r#"
import hashlib, json, os, sys
from pathlib import Path
from core import canonical, digest
import ops_retirement as r

NOW = 1767000000
KEY = "0123456789abcdef0123456789abcdef"  # gitleaks:allow synthetic retirement key ID
OWNER = digest("new-owner-token")
D, S = Path(sys.argv[1]), sys.argv[2]
inst = D / "inst"
home, fences, out = inst / "home", inst / ".mw-fences", D / "out"
for d in (home, fences, out):
    d.mkdir(parents=True)

def put(path, data, mode=0o600):
    path = Path(path) if isinstance(path, str) else path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    os.chmod(path, mode)

put(home / "state.db", b"database bytes")
put(home / "writer.json", "{}")
art = b"artifact"
put(home / "artifacts" / hashlib.sha256(art).hexdigest(), art)
put(home / "logs" / "scheduler.jsonl", "{}\n")
put(home / "repos" / "deep" / "nested" / "file.txt", "x")
put(home / "workspaces" / "caf\u00e9.txt", "unicode")
os.makedirs(home / "intelligence", exist_ok=True)
put(home / "intelligence" / "emoji \U0001f600 del\x7f \"q\"", "names Python escapes")
if S.startswith("keys"):
    put(home / "keys" / "release.pem", "PEM")
os.chmod(home, 0o700)
export = out / "backup.tar"
put(export, "backup archive")
auth = fences / "writer"
put(auth, OWNER if S != "writer-drift" else "someone else")

fd = os.open(home, r.DIRECTORY)
tree = r.inventory(fd)
os.close(fd)
m = dict(id=KEY, retain_until=NOW - 100, issued=NOW - 200, instance="inst-1", sha256=r.sha(export),  # gitleaks:allow synthetic
         home=digest(str(home)), authority=str(auth), prior=digest("old-owner-token"),
         root=r.identity(home.lstat()), tree=tree)
if S == "retained":
    m["retain_until"] = NOW + 100
if S == "home-replaced":
    m["root"] = [0, 0]
if S == "bad-key":
    m["id"] = "XYZ"
if S == "key-int":
    m["id"] = 5
if S == "no-tree":
    del m["tree"]
if S == "issued-text":
    m["issued"] = "later"
data = canonical(m).encode() if S != "bad-json" else b"{not json"
manifest = Path(str(export) + ".retirement.json")
put(manifest, data)
msha = hashlib.sha256(data).hexdigest()
put(auth.with_name(KEY + ".policy"), msha if S != "policy-mismatch" else "0" * 64)
ack = dict(id=KEY, instance="inst-1", sha256=m["sha256"], prior=m["prior"],
           owner=OWNER if S != "custody-owner" else m["prior"], received=NOW - 50)
if S != "no-custody":
    put(auth.with_name(KEY + ".custody"), canonical(ack))

if S == "backup-changed":
    put(export, "changed archive")
if S == "tree-changed":
    put(home / "logs" / "extra.log", "new")
if S == "symlink":
    os.symlink("/etc/hosts", home / "link")
if S == "interrupted":
    holding = inst / (".mw-retiring-" + KEY)
    os.rename(home, holding)
    os.unlink(holding / "writer.json")
escrow = D / "escrow"
if S == "keys-escrow":
    put(escrow / "release.pem", "PEM")

args = ["--home", str(home), "--instance", "inst-1", "--export", str(export), "--manifest-sha256", msha]
confirm = ["--confirm", "remove:inst-1:" + KEY]
if S in ("confirm", "interrupted", "twice"):
    args += confirm
if S == "keys-escrow":
    args += confirm + ["--escrow", str(escrow)]
if S == "wrong-confirm":
    args += ["--confirm", "remove:other"]
if S == "drift":
    args[-1] = "0" * 64
if S == "instance":
    args[3] = "inst-2"
if S == "relative-home":
    args[1] = "inst/home"
if S == "short-home":
    args[1] = "/tmp"
if S == "export-inside":
    args[5] = str(home / "backup.tar")
if S == "missing-arg":
    args = args[2:]
if S == "help":
    args = ["-h"]
if S == "prefix":
    args = ["--home=" + str(home), "--inst", "inst-1", "--exp=" + str(export), "--man", msha, "--con",
            "remove:inst-1:" + KEY]
if S == "ambiguous":
    args += ["--e", "x"]
if S == "extra":
    args += ["positional"]
if S == "option-value":
    args = ["--home", "-x"] + args[2:]
print(json.dumps(dict(args=args, manifest=msha)))
"#;

const SCENARIOS: [&str; 30] = [
    "eligible",
    "confirm",
    "twice",
    "wrong-confirm",
    "drift",
    "instance",
    "backup-changed",
    "retained",
    "issued-text",
    "no-custody",
    "custody-owner",
    "writer-drift",
    "tree-changed",
    "keys",
    "keys-escrow",
    "interrupted",
    "relative-home",
    "short-home",
    "export-inside",
    "missing-arg",
    "help",
    "prefix",
    "ambiguous",
    "extra",
    "option-value",
    "bad-json",
    "symlink",
    "home-replaced",
    "policy-mismatch",
    "bad-key",
];
const MORE: [&str; 2] = ["key-int", "no-tree"];

/// Every path under `dir` (relative, sorted) with its kind, and the contents of each proof.
fn listing(dir: &Path, manifest: &str) -> Vec<String> {
    fn walk(base: &Path, dir: &Path, out: &mut Vec<String>, manifest: &str) {
        let Ok(read) = std::fs::read_dir(dir) else {
            return;
        };
        for entry in read.map(Result::unwrap) {
            let path = entry.path();
            let rel = path
                .strip_prefix(base)
                .unwrap()
                .to_string_lossy()
                .into_owned();
            let kind = entry.file_type().unwrap();
            if kind.is_dir() {
                out.push(format!("{rel}/"));
                walk(base, &path, out, manifest);
            } else if rel.ends_with(".removed.json") {
                let text = std::fs::read_to_string(&path).unwrap();
                out.push(format!("{rel} {}", text.replace(manifest, "<manifest>")));
            } else {
                out.push(rel);
            }
        }
    }
    let mut out = Vec::new();
    walk(dir, dir, &mut out, manifest);
    out.sort();
    out
}

fn build(dir: &Path, scenario: &str, script: &Path) -> (Vec<String>, String) {
    std::fs::create_dir_all(dir).unwrap();
    let (out, code) = python(
        &[
            "--script",
            script.to_str().unwrap(),
            dir.to_str().unwrap(),
            scenario,
        ],
        None,
    );
    assert_eq!(code, 0, "builder failed for {scenario}");
    let v: Value = serde_json::from_str(&out).unwrap();
    let args = v["args"]
        .as_array()
        .unwrap()
        .iter()
        .map(|a| a.as_str().unwrap().to_string())
        .collect();
    (args, v["manifest"].as_str().unwrap().to_string())
}

fn command(scratch: &Path, script: &Path, scenario: &str) {
    let base = scratch.join(scenario);
    let (py_dir, rs_dir) = (base.join("py"), base.join("rs"));
    let (py_args, py_manifest) = build(&py_dir, scenario, script);
    let (rs_args, rs_manifest) = build(&rs_dir, scenario, script);
    let runs = if scenario == "twice" { 2 } else { 1 };
    for run in 0..runs {
        let mut argv = vec!["--script".to_string()];
        argv.push(
            root()
                .join("engine/ops_retirement.py")
                .display()
                .to_string(),
        );
        argv.extend(py_args.iter().cloned());
        let argv: Vec<&str> = argv.iter().map(String::as_str).collect();
        let (py_out, py_code) = python(&argv, None);
        let (rs_out, rs_code) = match retirement::main(&rs_args, &root()) {
            Ok(r) => r,
            Err(e) => panic!("{scenario}: Rust fell back: {}", e.message),
        };
        // The help names the script as Python's argv[0] does.
        assert_eq!(
            (rs_out.replace(&rs_manifest, "<manifest>"), rs_code),
            (py_out.replace(&py_manifest, "<manifest>"), py_code),
            "{scenario} run {run}: output and status"
        );
        assert_eq!(
            listing(&rs_dir, &rs_manifest),
            listing(&py_dir, &py_manifest),
            "{scenario} run {run}: remaining paths"
        );
        if std::env::var("MW_RETIREMENT_SHOW").is_ok() {
            eprintln!("{scenario}: {} {}", rs_code, rs_out.trim_end());
        }
    }
}

fn outcome(result: Result<Value, Error>) -> Value {
    match result {
        Ok(v) => json!({ "ok": v }),
        Err(e) if e.code == FALLBACK => json!({ "fallback": e.message }),
        Err(e) => match e.exception {
            Some(name) => json!({ "raised": name }),
            None => json!({"error": e.code, "message": e.text()}),
        },
    }
}

const PRELUDE: &str = r#"
import json, os, sys
from pathlib import Path
sys.path.insert(0, "engine")
from core import Context, Error, canonical, digest
import ops_retirement as r

def show(f):
    try:
        out = dict(ok=f())
    except Error as e:
        out = dict(error=e.code, message=str(e))
    except Exception as e:
        out = dict(raised=type(e).__name__)
    print(canonical(out))
"#;

/// Run Python `expr` on the home (a fresh `Context` per call), then `rust` on a fresh `Store`.
fn helper(home: &Path, expr: &str, rust: impl FnOnce(&mut Store) -> Result<Value, Error>) -> Value {
    let script = format!(
        "{PRELUDE}\nc = Context(Path(os.environ['MW_HOME']).resolve(), 'retire')\nshow(lambda: {expr})\nc.db.rollback()\nc.close()\n"
    );
    let (out, code) = python(&["-c", &script], Some(home));
    assert_eq!(code, 0, "python failed: {expr}");
    let expected: Value = serde_json::from_str(out.trim()).unwrap();
    let Open::Ready(mut store) = Store::open(home, &root(), "retire", false) else {
        panic!("could not open the Rust store");
    };
    let actual = outcome(rust(&mut store));
    store.rollback();
    drop(store);
    assert_eq!(actual, expected, "{expr}");
    if std::env::var("MW_RETIREMENT_SHOW").is_ok() {
        eprintln!("{expr}: {actual}");
    }
    actual
}

fn controller(home: &Path, q: &str) {
    let mut p = Command::new("python3")
        .args(["-I", "-B"])
        .arg(root().join("engine-rs/shadow/python_entry.py"))
        .arg(root().join("engine"))
        .env("MW_HOME", home)
        .env("MW_SHADOW_CLOCK", CLOCK)
        .env("MW_SHADOW_SEED", "fresh")
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .spawn()
        .expect("python3");
    use std::io::Write;
    p.stdin.take().unwrap().write_all(q.as_bytes()).unwrap();
    assert!(p.wait().unwrap().success());
}

fn helpers(scratch: &Path) {
    let dir = scratch.join("helpers");
    let home = dir.join("home");
    std::fs::create_dir_all(&home).unwrap();
    for d in [&dir, &home] {
        std::fs::set_permissions(d, std::os::unix::fs::PermissionsExt::from_mode(0o700)).unwrap();
    }
    controller(&home, r#"{"op":"setup","schema":1,"args":{}}"#);
    controller(
        &home,
        r#"{"op":"health","schema":1,"args":{},"request":"fresh-home"}"#,
    );
    let home = home.canonicalize().unwrap();

    // plan: retention values, then the scope check on a fresh home.
    for a in [
        json!({}),
        json!({"retain_until": null}),
        json!({"retain_until": -1}),
        json!({"retain_until": 1.5}),
        json!({"retain_until": "soon"}),
        json!({"retain_until": 9_223_372_036_854_775_808u64}),
        json!({"retain_until": 1_767_000_100}),
    ] {
        let text = a.to_string();
        helper(&home, &format!("r.plan(c, json.loads({text:?}))"), |c| {
            mw_store::reset_test_ids();
            retirement::plan(c, &a)
        });
    }
    // Each kind of unowned or unsafe entry, removed again before the next.
    let cases: [(&str, &[u8]); 6] = [
        ("notes.txt", b"operator file"),
        ("artifacts/abc", b"not its digest"),
        ("logs/scheduler.jsonl", b"{}\n"),
        ("keys/other.key", b"k"),
        ("archive/deep/x", b"x"),
        ("intelligence/caf\u{e9}", b"kept"),
    ];
    for (rel, data) in cases {
        let path = home.join(rel);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(&path, data).unwrap();
        helper(&home, "r.check_scope(c)", |c| {
            retirement::check_scope(c).map(|()| Value::Null)
        });
        std::fs::remove_file(&path).unwrap();
    }
    std::os::unix::fs::symlink("/etc/hosts", home.join("link")).unwrap();
    helper(&home, "r.check_scope(c)", |c| {
        retirement::check_scope(c).map(|()| Value::Null)
    });
    std::fs::remove_file(home.join("link")).unwrap();
    std::fs::write(home.join("mw.sock"), b"").unwrap();
    helper(&home, "r.check_scope(c)", |c| {
        retirement::check_scope(c).map(|()| Value::Null)
    });
    std::fs::remove_file(home.join("mw.sock")).unwrap();
    // A release still restoring service blocks retirement like a live one (#232).
    for (state, restoring) in [
        ("done", json!(true)),
        ("done", json!(0)),
        ("canary", json!(null)),
    ] {
        let data = json!({"state": state, "restoring": restoring});
        let text = data.to_string();
        helper(
            &home,
            &format!("(c.put('release', 'r1', json.loads({text:?})), r.check_scope(c))[1]"),
            |c| {
                c.put("release", "r1", data.as_object().unwrap(), None)?;
                retirement::check_scope(c).map(|()| Value::Null)
            },
        );
    }

    // seal: the sidecar and pinned policy each twin writes are compared, then removed.
    let art = b"sealed artifact";
    std::fs::write(home.join("artifacts").join(mw_core::sha256_hex(art)), art).unwrap();
    std::fs::create_dir_all(home.join("repos/r1")).unwrap();
    std::fs::write(home.join("repos/r1/HEAD"), b"ref").unwrap();
    let fences = dir.join(".mw-fences");
    std::fs::create_dir_all(&fences).unwrap();
    let out = dir.join("out");
    std::fs::create_dir_all(&out).unwrap();
    // Inside the request's transaction SQLite refuses the checkpoint; `unlocked` commits first.
    for (retain, exported, unlocked) in [
        (json!(null), json!("full"), false),
        (json!(1_767_000_100), json!("full"), false),
        (json!(1_767_000_100), json!("full"), true),
        (json!(1_767_000_100), json!({}), true),
        (json!(1_767_000_100), json!("export"), true),
    ] {
        let unlock = if unlocked { "c.unlock()\n" } else { "" };
        let rec =
            json!({"id": "b1", "output": out.join("b.tar").to_str().unwrap(), "sha256": "ab"});
        let auth = json!({"path": fences.join("writer").to_str().unwrap(), "token": "old"});
        let policy =
            json!({"id": "0123456789abcdef0123456789abcdef", "retain_until": retain, "issued": 1});
        // Python's `exported` covers every backed-up file, read from the tree it seals.
        let exported_expr = if exported == json!("full") {
            "{str(p.relative_to(c.home)): r.sha(p) for p in c.home.rglob('*') if p.relative_to(c.home).parts[0] in r.BACKUP_DIRS and p.is_file()}"
        } else {
            &format!("json.loads({:?})", exported.to_string())
        };
        let mut seen = Vec::new();
        for side in ["python", "rust"] {
            let result = if side == "python" {
                let script = format!(
                    "{PRELUDE}\nc = Context(Path(os.environ['MW_HOME']).resolve(), 'retire')\n\
                     rec, auth, policy = json.loads({:?}), json.loads({:?}), json.loads({:?})\n\
                     exported = {exported_expr}\n{unlock}show(lambda: r.seal(c, rec, auth, policy, exported))\nc.db.rollback()\nc.close()\n",
                    rec.to_string(),
                    auth.to_string(),
                    policy.to_string()
                );
                let (o, code) = python(&["-c", &script], Some(&home));
                assert_eq!(code, 0);
                serde_json::from_str::<Value>(o.trim()).unwrap()
            } else {
                let Open::Ready(store) = Store::open(&home, &root(), "retire", false) else {
                    panic!("store");
                };
                if unlocked {
                    store.unlock().unwrap();
                }
                let exported = if exported == json!("full") {
                    let mut m = serde_json::Map::new();
                    for top in retirement::BACKUP_DIRS {
                        let d = home.join(top);
                        for e in walk(&d) {
                            let rel = e.strip_prefix(&home).unwrap().to_str().unwrap().to_string();
                            m.insert(rel, json!(retirement::sha(&e).unwrap()));
                        }
                    }
                    Value::Object(m)
                } else {
                    exported.clone()
                };
                let r = outcome(retirement::seal(&store, &rec, &auth, &policy, &exported));
                store.rollback();
                r
            };
            let sidecar = out.join("b.tar.retirement.json");
            let pin = fences.join("0123456789abcdef0123456789abcdef.policy");
            let files: Vec<Option<String>> = [&sidecar, &pin]
                .iter()
                .map(|p| std::fs::read_to_string(p).ok())
                .collect();
            for p in [&sidecar, &pin] {
                let _ = std::fs::remove_file(p);
            }
            seen.push((result, files));
        }
        assert_eq!(
            seen[0], seen[1],
            "seal with retain_until {retain} and {exported}"
        );
        if std::env::var("MW_RETIREMENT_SHOW").is_ok() {
            eprintln!("seal {retain} {exported}: {:?}", seen[1]);
        }
    }

    // custody: the receipt each writes is compared, then removed.
    for meta in [
        json!({}),
        json!({"retirement": null}),
        json!({"retirement": {"id": "short"}, "instance": "i", "fence": "f"}),
        json!({"retirement": {"id": 7}}),
        json!({"retirement": {"id": "0123456789abcdef0123456789abcdef"}, "instance": "i", "fence": "f"}),
        json!({"retirement": {"id": "0123456789abcdef0123456789abcdef"}, "instance": "i"}),
    ] {
        let auth = fences.join("writer");
        let receipt = fences.join("0123456789abcdef0123456789abcdef.custody");
        let text = meta.to_string();
        let expr = format!(
            "r.custody(Path({:?}), json.loads({text:?}), 'archive-sha', dict(token='new'))",
            auth.to_str().unwrap()
        );
        let script = format!("{PRELUDE}\nshow(lambda: {expr})\n");
        let (o, code) = python(&["-c", &script], None);
        assert_eq!(code, 0);
        let expected: Value = serde_json::from_str(o.trim()).unwrap();
        let py_file = std::fs::read_to_string(&receipt).ok();
        let _ = std::fs::remove_file(&receipt);
        let actual = outcome(
            retirement::custody(
                &auth,
                &meta,
                &json!("archive-sha"),
                &json!({"token": "new"}),
            )
            .map(|()| Value::Null),
        );
        let rs_file = std::fs::read_to_string(&receipt).ok();
        let _ = std::fs::remove_file(&receipt);
        if std::env::var("MW_RETIREMENT_SHOW").is_ok() {
            eprintln!("custody {meta}: {actual} {rs_file:?}");
        }
        assert_eq!((actual, rs_file), (expected, py_file), "custody {meta}");
    }
}

/// Regular files under `dir`, recursively.
fn walk(dir: &Path) -> Vec<PathBuf> {
    let mut out = Vec::new();
    let Ok(read) = std::fs::read_dir(dir) else {
        return out;
    };
    for e in read.map(Result::unwrap) {
        let p = e.path();
        if e.file_type().unwrap().is_dir() {
            out.extend(walk(&p));
        } else if e.file_type().unwrap().is_file() {
            out.push(p);
        }
    }
    out
}

#[test]
fn ops_retirement_matches_python() {
    // SAFETY: the only test in this binary; set before any thread reads the clock.
    #[allow(unsafe_code)]
    unsafe {
        std::env::set_var("MW_SHADOW_CLOCK", CLOCK);
        std::env::set_var("MW_SHADOW_SEED", "retirement");
    }
    let scratch = std::env::temp_dir().join(format!("mw-retire-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&scratch);
    std::fs::create_dir_all(&scratch).unwrap();
    std::fs::set_permissions(
        &scratch,
        std::os::unix::fs::PermissionsExt::from_mode(0o700),
    )
    .unwrap();
    let scratch = scratch.canonicalize().unwrap();
    let script = scratch.join("build.py");
    std::fs::write(&script, BUILD).unwrap();
    for scenario in SCENARIOS.iter().chain(MORE.iter()) {
        command(&scratch, &script, scenario);
    }
    helpers(&scratch);
    let _ = std::fs::remove_dir_all(&scratch);
}
