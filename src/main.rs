//! Millwright controller. RPC uses one bounded JSON document per private stream.
use serde_json::{Value, json};
use std::{
    env, fs,
    io::{self, IsTerminal, Read, Write},
    os::unix::{
        fs::{DirBuilderExt, PermissionsExt},
        net::{UnixListener, UnixStream},
    },
    path::PathBuf,
    process::{Command, ExitCode, Stdio},
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
    thread,
    time::Duration,
};
mod argparse;
mod ci;
mod engine;
mod enroll;
mod evidence;
mod gateway;
mod mcp;
mod operator;
mod pyj;
mod quality;
mod review;
mod session;
mod tunnel;
type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;
const LIMIT: u64 = 16 << 20;
fn home() -> PathBuf {
    env::var_os("MW_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(env::var_os("HOME").expect("HOME")).join(".millwright"))
}
fn root() -> Result<PathBuf> {
    let exe = env::current_exe()?;
    let base = exe.parent().unwrap().parent().unwrap();
    Ok(if base.file_name().unwrap() == "target" {
        base.parent().unwrap()
    } else {
        base
    }
    .to_owned())
}
fn read(r: impl Read) -> Result<Value> {
    let mut v = Vec::new();
    r.take(LIMIT + 1).read_to_end(&mut v)?;
    if v.len() as u64 > LIMIT {
        return Err("request too large".into());
    }
    Ok(serde_json::from_slice(&v)?)
}
fn command(mut cmd: Command, v: &Value) -> Result<Value> {
    let mut proc = cmd.stdin(Stdio::piped()).stdout(Stdio::piped()).spawn()?;
    proc.stdin
        .take()
        .unwrap()
        .write_all(&serde_json::to_vec(v)?)?;
    let result = proc.wait_with_output()?;
    if result.stdout.is_empty() {
        return Err(format!(
            "operation interrupted ({}) - reconcile before retry",
            result.status
        )
        .into());
    }
    Ok(serde_json::from_slice(&result.stdout)?)
}
/// Serve one request in this process: the Rust engine, or the Python controller when Rust declines
/// or `MW_ENGINE=python` (src/engine.rs).
fn local(v: &Value, timer: bool) -> Result<Value> {
    engine::serve(v, &root()?, &home(), timer, &mut engine::record)
}
fn socket() -> PathBuf {
    home().join("mw.sock")
}
fn send(v: &Value) -> Result<Value> {
    match UnixStream::connect(socket()) {
        Ok(mut s) => {
            s.write_all(&serde_json::to_vec(&engine::sorted(v))?)?;
            s.shutdown(std::net::Shutdown::Write)?;
            let mut out = Vec::new();
            s.read_to_end(&mut out)?;
            Ok(serde_json::from_slice(&out)?)
        }
        Err(e)
            if matches!(
                e.kind(),
                io::ErrorKind::ConnectionRefused | io::ErrorKind::NotFound
            ) =>
        {
            local(v, false)
        }
        // A long private home can exceed sockaddr_un before connect even
        // checks the filesystem. Only fall back for a genuinely absent entry.
        Err(e)
            if e.kind() == io::ErrorKind::InvalidInput
                && fs::symlink_metadata(socket())
                    .is_err_and(|err| err.kind() == io::ErrorKind::NotFound) =>
        {
            local(v, false)
        }
        Err(e) => Err(e.into()),
    }
}
fn serve() -> Result<()> {
    if !home().join("state.db").is_file() {
        return Err("run setup first".into());
    }
    if fs::metadata(home())?.permissions().mode() & 0o077 != 0 {
        return Err("private home required".into());
    }
    if UnixStream::connect(socket()).is_ok() {
        return Err("controller already active".into());
    }
    let controller_lock = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(home().join("controller.lock"))?;
    controller_lock.try_lock()?;
    if socket().exists() {
        use std::os::unix::fs::FileTypeExt;
        if !fs::symlink_metadata(socket())?.file_type().is_socket() {
            return Err("reserved socket path occupied".into());
        }
        fs::remove_file(socket())?
    }
    let listener = UnixListener::bind(socket())?;
    fs::set_permissions(socket(), fs::Permissions::from_mode(0o600))?;
    // An installed factory follows new releases unless its operator turned that off.
    let base = root()?;
    if cfg!(target_os = "linux")
        && base
            .parent()
            .is_some_and(|x| x.file_name().is_some_and(|x| x == "versions"))
    {
        // Started before `engine::prepare`, with this process's own umask and environment.
        let update = Command::new("python3")
            .arg("-IB")
            .arg(base.join("scripts/update_host.py"))
            .stdout(Stdio::null())
            .spawn();
        thread::spawn(move || {
            if let Ok(mut child) = update {
                let _ = child.wait();
            }
        });
    }
    // The in-process engine needs the controller's process settings before any request thread.
    // Also when the operator chose Python: the setting is read at each request, and can change.
    if mw_engine::stage::entry("controller") {
        engine::prepare(&home());
    }
    // Autonomous polling is explicitly enabled by commission and local policy.
    thread::spawn(|| {
        let mut poll = Value::Null;
        // The poll runs every 5 seconds: record its fallback when the reason changes, not each time.
        let mut last = String::new();
        let mut once = |home: &std::path::Path, op: &str, why: &str| {
            if last != why {
                last = why.to_string();
                engine::record(home, op, why);
            }
        };
        loop {
            let q = json!({"schema":1,"op":"tick","args":{},"poll":poll});
            let reply = root().and_then(|r| engine::serve(&q, &r, &home(), true, &mut once));
            poll = Value::Null;
            match reply {
                Ok(r) if r["ok"] == true => {
                    poll = r["result"]["poll"].clone();
                    if r["result"]["start"] == true {
                        // A ticket can take an hour. Everything else goes on meanwhile.
                        thread::spawn(|| {
                            match local(&json!({"schema":1,"op":"dispatch","args":{}}), false) {
                                Ok(r) if r["ok"] == true => {}
                                Ok(r) => eprintln!("dispatch: {}", r["reason"]),
                                Err(e) => eprintln!("{e}"),
                            }
                        });
                    }
                }
                Ok(r) => eprintln!("tick: {}", r["reason"]),
                Err(e) => eprintln!("{e}"),
            }
            thread::sleep(Duration::from_secs(5))
        }
    });
    let active = Arc::new(AtomicUsize::new(0));
    for conn in listener.incoming() {
        let mut s = conn?;
        if active.load(Ordering::SeqCst) >= 32 {
            continue;
        }
        let n = active.clone();
        n.fetch_add(1, Ordering::SeqCst);
        thread::spawn(move || {
            let _ = s.set_read_timeout(Some(Duration::from_secs(10)));
            let _ = s.set_write_timeout(Some(Duration::from_secs(30)));
            if let Ok(q) = read(&s) {
                let r = local(&q, false).unwrap_or_else(
                    |e| json!({"ok":false,"reason":"interrupted","message":e.to_string()}),
                );
                let _ = s.write_all(engine::sorted(&r).to_string().as_bytes());
            }
            n.fetch_sub(1, Ordering::SeqCst);
        });
    }
    Ok(())
}
fn parse(mut words: Vec<String>) -> Result<Value> {
    if words
        .first()
        .is_some_and(|x| x == "rpc" || x == "worker-rpc")
    {
        let mut v = read(io::stdin())?;
        if !v.is_object() {
            return Err("object required".into());
        }
        if words[0] == "worker-rpc" {
            v["restricted"] = json!(true)
        }
        return Ok(v);
    }
    if words.iter().any(|s| s == "--help" || s == "-h") || words.is_empty() {
        words = vec!["help".into()]
    }
    let mut a = json!({});
    let mut op = vec![];
    let mut req = json!({"schema":1});
    let mut it = words.into_iter().peekable();
    while let Some(x) = it.next() {
        if x == "--json" {
            continue;
        }
        if x == "-" || x.starts_with('{') {
            let obj: Value = if x == "-" {
                read(io::stdin())?
            } else {
                serde_json::from_str(&x)?
            };
            a.as_object_mut().unwrap().extend(
                obj.as_object()
                    .ok_or("arguments must be an object")?
                    .clone(),
            );
        } else if let Some(flag) = x.strip_prefix("--") {
            let value = if it.peek().is_some_and(|x| !x.starts_with("--")) {
                let s = it.next().unwrap();
                serde_json::from_str(&s).unwrap_or(Value::String(s))
            } else {
                json!(true)
            };
            match flag {
                "request" => req["request"] = value,
                "target" => req["target"] = value,
                _ => a[flag.replace('-', "_")] = value,
            }
        } else if op.join(".") == "project.migrate" {
            if a["paths"].is_null() {
                a["paths"] = json!([])
            }
            a["paths"].as_array_mut().unwrap().push(json!(x))
        } else {
            op.push(x)
        }
    }
    let op = op.join(".");
    let ingest = op == "project.adopt"
        || (op == "project.migrate"
            && a["from"] == "lisa"
            && ["apply", "resume", "rollback", "status"]
                .iter()
                .all(|key| a.get(key).is_none()));
    if ingest
        && a.get("issue_ownership").is_none()
        && io::stdin().is_terminal()
        && io::stderr().is_terminal()
    {
        eprint!(
            "Should the factory own issue triage? Yes includes all GitHub issues. No uses a label (default: millwright). [Y/n] "
        );
        let mut answer = String::new();
        if io::stdin().read_line(&mut answer)? == 0 {
            return Err("answer_yes_or_no".into());
        }
        a["issue_ownership"] = match answer.trim().to_ascii_lowercase().as_str() {
            "" | "y" | "yes" => json!("factory"),
            "n" | "no" => json!("shared"),
            _ => return Err("answer_yes_or_no".into()),
        };
    }
    req["op"] = json!(op);
    req["args"] = a;
    Ok(req)
}
fn run() -> Result<bool> {
    let mut words: Vec<_> = env::args().skip(1).collect();
    if words == ["--version"] {
        println!("millwright {}", env!("CARGO_PKG_VERSION"));
        return Ok(true);
    }
    // Direct operator commands. Explicit operator actions can target a local controller. No RPC or project plugins.
    if matches!(
        words.first().map(String::as_str),
        Some(
            "session"
                | "factory"
                | "login"
                | "enroll"
                | "ci"
                | "cd"
                | "foundation"
                | "account"
                | "gateway"
                | "door"
        )
    ) {
        let (script, skip) = match (words[0].as_str(), words.get(1).map(String::as_str)) {
            ("factory", Some("agent" | "mcp")) => ("operator_agent.py", 1),
            ("gateway", Some("aws")) => ("gateway_cloud.py", 2),
            ("gateway", Some("link")) => ("gateway_link.py", 2),
            ("gateway", _) => ("gateway.py", 1),
            ("enroll", _) => ("enroll.py", 1),
            ("login", _) => ("factory.py", 0),
            ("factory", _) => ("factory.py", 1),
            ("session", _) => ("session.py", 1),
            ("door", _) => ("door.py", 1),
            ("cd", _) => ("promotion.py", 1),
            ("ci", Some("collect")) => ("ci_collect.py", 2),
            ("ci", Some("observe")) => ("ci_outcomes.py", 2),
            ("ci", Some("baseline")) => ("ci_baseline.py", 2),
            ("ci", Some("history")) => ("ci_history.py", 2),
            _ => ("infrastructure.py", 0),
        };
        // Ported helpers run in this process once the stage switches them on, unless the operator
        // chose Python (src/engine.rs).
        let on = |entry: &str| engine::rust(&home(), entry);
        {
            match script {
                "ci_baseline.py" if on("ci") => return Ok(ci::baseline_main(&words[skip..])),
                "ci_outcomes.py" if on("ci") => {
                    return Ok(ci::observe_main(&root()?, &words[skip..]));
                }
                "ci_collect.py" if on("ci") => {
                    // Python exits 2 on a refusal, as the script does.
                    let code = ci::collect_main(&root()?, &words[skip..]);
                    if code > 1 {
                        std::io::stdout().flush()?;
                        std::process::exit(code.into());
                    }
                    return Ok(code == 0);
                }
                // A value Rust cannot hold exactly goes to the script before any effect.
                "enroll.py" if on("enroll") => match enroll::main(&root()?, &words[skip..]) {
                    Ok(code) => {
                        // Python exits 2 on a refusal or a usage error, as the script does.
                        if code > 1 {
                            std::io::stdout().flush()?;
                            std::process::exit(code.into());
                        }
                        return Ok(code == 0);
                    }
                    Err(why) => engine::record(&home(), "enroll", why),
                },
                // A command line Rust does not reproduce goes to the script before any effect.
                "session.py" if on("session") => match session::main(&words[skip..]) {
                    Ok(ok) => return Ok(ok),
                    Err(why) => engine::record(&home(), "session", why),
                },
                "gateway.py" if on("gateway") => match gateway::main(&root()?, &words[skip..]) {
                    Ok(ok) => return Ok(ok),
                    Err(why) => engine::record(&home(), "gateway", why),
                },
                "operator_agent.py" if on("operator") => {
                    match operator::main(&root()?, &words[skip..]) {
                        Ok(ok) => return Ok(ok),
                        Err(why) => engine::record(&home(), "operator_agent", why),
                    }
                }
                _ => {}
            }
        }
        let mut cmd = Command::new("python3");
        cmd.args(["-I", "-B"])
            .arg(root()?.join("scripts").join(script))
            .args(&words[skip..]);
        if script == "session.py" {
            cmd.env("MW_SESSION_BIN", env::current_exe()?);
        }
        if script == "door.py" {
            cmd.env("MW_DOOR_BIN", env::current_exe()?);
        }
        if !matches!(
            script,
            "session.py"
                | "door.py"
                | "enroll.py"
                | "ci_outcomes.py"
                | "ci_collect.py"
                | "ci_history.py"
        ) && (script != "factory.py"
            || !matches!(
                words.get(skip).map(String::as_str),
                Some("login" | "github")
            ))
        {
            cmd.env_remove("MW_HOME");
        }
        let port = match script {
            "enroll.py" => Some("enroll"),
            "ci_collect.py" => Some("ci"),
            _ => None,
        };
        if port.is_some_and(mw_engine::stage::entry) {
            // From their stage on, their Rust ports exit 2 on a refusal or a usage error, as the
            // scripts do: so does the script itself here, under MW_ENGINE=python or after a
            // fallback. Before it, the command exits 1 on any failure, as the published one does.
            let status = cmd.status()?;
            match status.code() {
                Some(code) if code > 1 => {
                    std::io::stdout().flush()?;
                    std::process::exit(code);
                }
                _ => return Ok(status.success()),
            }
        }
        if matches!(words[0].as_str(), "gateway" | "door") {
            // Stop the actual socket owner when an operator terminates the service.
            use std::os::unix::process::CommandExt;
            return Err(cmd.exec().into());
        }
        return Ok(cmd.status()?.success());
    }
    if words == ["serve"] {
        serve()?;
        return Ok(true);
    }
    let host = if let Some(i) = words
        .iter()
        .position(|s| s == "--host" && words.first().is_none_or(|x| x != "provision"))
    {
        words.remove(i);
        if i >= words.len() {
            return Err("missing host".into());
        }
        Some(words.remove(i))
    } else {
        None
    };
    let pretty = words.contains(&"--pretty".to_string())
        || words.is_empty()
        || words.iter().any(|w| w == "--help");
    words.retain(|s| s != "--pretty");
    // Checkout writes are local CLI operations only. Never route them through
    // a controller socket, RPC input, worker credentials or SSH.
    let checkout = words
        .first()
        .is_some_and(|s| s == "embed" || s.starts_with("embed."));
    let mut q = parse(words)?;
    if q["op"] == "setup" {
        if let Some(path) = q["args"]["config"].as_str() {
            q["args"] = read(fs::File::open(path)?)?;
        }
        if q["args"]["guided"] == true {
            eprintln!("Private installation. No external charges, chat or publication enabled.");
            let mut label = String::new();
            let mut slots = String::new();
            for (prompt, answer) in [
                ("Instance label [private]", &mut label),
                ("Concurrent heavy jobs [1]", &mut slots),
            ] {
                eprint!("{prompt} > ");
                io::stdin().read_line(answer)?;
                // EOF may return a partly entered value. Only Enter accepts an answer.
                if !answer.ends_with('\n') {
                    println!(
                        "{}",
                        engine::sorted(&json!({
                            "schema": 1, "ok": false, "reason": "incomplete_setup",
                            "message": "Input ended before setup was submitted.",
                            "next": "Retry setup --guided or supply a JSON file with --config."
                        }))
                    );
                    return Ok(false);
                }
            }
            let label = label.trim();
            let slots = slots.trim();
            q["args"] = json!({
                "label": if label.is_empty() { "private" } else { label },
                "slots": if slots.is_empty() { 1 } else { slots.parse::<u32>()? }
            });
            eprintln!("Check preflight, then commission. Enable autonomous dispatch separately.");
        }
    }
    let result = if checkout && q["op"] != "help" {
        if host.is_some() {
            return Err("embedded mode requires a local checkout".into());
        }
        engine::embedded(&q, &root()?, &home())?
    } else if let Some(h) = host {
        if h.starts_with('-')
            || !h
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || "-._@".contains(c))
        {
            return Err("invalid SSH alias".into());
        }
        let mut cmd = Command::new("ssh");
        cmd.args([
            "-T",
            "-oBatchMode=yes",
            "-oClearAllForwardings=yes",
            "-oStrictHostKeyChecking=yes",
            &h,
            "millwright",
            "rpc",
        ]);
        let mut response = command(cmd, &engine::sorted(&q))?;
        if q["op"] == "preview" && response["ok"] == true {
            response["result"] = if engine::rust(&home(), "tunnel") {
                tunnel::start(&h, &response["result"])?
            } else {
                let mut tunnel = Command::new("python3");
                tunnel
                    .args(["-I", "-B"])
                    .arg(root()?.join("engine/ops_tunnel.py"))
                    .args([&h, "start"]);
                // With sorted keys, as the binary handed it before it linked the engine's ordered maps.
                command(tunnel, &engine::sorted(&response["result"]))?
            };
        }
        response
    } else {
        if q["op"] == "setup" {
            fs::DirBuilder::new()
                .recursive(true)
                .mode(0o700)
                .create(home())?;
        }
        send(&q)?
    };
    // Keys print sorted, as they did before the binary linked the engine's ordered maps.
    let result = engine::sorted(&result);
    if pretty {
        println!("{}", serde_json::to_string_pretty(&result)?)
    } else {
        println!("{result}")
    }
    Ok(result["ok"] == true)
}
/// Run `scripts/SCRIPT` as the Python engine of a local command, named `prog` as the command is, so
/// its usage and errors read as the Rust command's do. Its exit status is the command's.
fn script_as(install: &std::path::Path, script: &str, prog: &str, args: &[String]) -> ExitCode {
    // exec, not runpy: argparse names the program after argv[0] only when __main__ has no spec.
    const RUN: &str = "import sys; sys.path[:0] = [sys.argv[1], sys.argv[2]]; ref = sys.argv[3]; \
        sys.argv = [sys.argv[4], *sys.argv[5:]]; \
        exec(compile(open(ref, 'rb').read(), ref, 'exec'), {'__name__': '__main__', '__file__': ref})";
    let status = Command::new("python3")
        .args(["-I", "-B", "-c", RUN])
        .arg(install.join("scripts"))
        .arg(install.join("engine"))
        .arg(install.join("scripts").join(script))
        .arg(prog)
        .args(args)
        .status();
    match status.map(|s| s.code()) {
        Ok(Some(code)) => ExitCode::from(u8::try_from(code).unwrap_or(1)),
        Ok(None) => ExitCode::FAILURE,
        Err(e) => {
            eprintln!("python3: {e}");
            ExitCode::FAILURE
        }
    }
}
fn main() -> ExitCode {
    // The loopback preview service that `--host ALIAS preview` starts. Internal: stdout carries
    // only its port to the parent.
    let args: Vec<String> = env::args().skip(1).collect();
    if args.first().is_some_and(|x| x == tunnel::SERVE) && mw_engine::stage::entry("tunnel") {
        return match tunnel::serve_main(&args[1..]) {
            Ok(()) => ExitCode::SUCCESS,
            Err(e) => {
                eprintln!("{e}");
                ExitCode::from(2)
            }
        };
    }
    // The operator's engine choice (src/engine.rs, docs/engine.md), in every stage.
    if args.first().is_some_and(|w| w == "engine") {
        let (out, code) = engine::command(&home(), &args[1..]);
        println!("{}", engine::sorted(&out));
        return ExitCode::from(code);
    }
    // Local signers for independent auditors: no controller, home, network or fallback. Before
    // their stage, or when the operator chose Python, they run the scripts they replace, under the
    // same command name.
    let python = |entry: &str, words: usize, script: &str, prog: &str| -> Option<ExitCode> {
        if engine::rust(&home(), entry) {
            return None;
        }
        Some(match root() {
            Ok(install) => script_as(&install, script, prog, &args[words..]),
            Err(e) => {
                eprintln!("{e}");
                ExitCode::FAILURE
            }
        })
    };
    if args.len() >= 2 && args[0] == "metrics" && args[1] == "page" {
        return python(
            "metrics_page",
            2,
            "evidence_page.py",
            "millwright metrics page",
        )
        .unwrap_or_else(|| ExitCode::from(evidence::main(&args[2..]) as u8));
    }
    if args.len() >= 2 && args[0] == "review" && review::is_command(&args[1]) {
        return python("review", 1, "reviewer.py", "millwright review")
            .unwrap_or_else(|| ExitCode::from(review::main(&args[1..]) as u8));
    }
    if args.first().is_some_and(|w| w == "quality-gate") {
        if let Some(code) = python(
            "quality_gate",
            1,
            "quality_gate.py",
            "millwright quality-gate",
        ) {
            return code;
        }
        return match root() {
            Ok(install) => ExitCode::from(quality::main(&install, &args[1..]) as u8),
            Err(e) => {
                eprintln!("{e}");
                ExitCode::FAILURE
            }
        };
    }
    match run() {
        Ok(true) => ExitCode::SUCCESS,
        Ok(false) => ExitCode::FAILURE,
        Err(e) => {
            println!(
                "{}",
                engine::sorted(
                    &json!({"ok":false,"schema":1,"reason":"transport","message":e.to_string(),"next":"inspect status and reconcile"})
                )
            );
            ExitCode::from(2)
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn cli() {
        let v = parse(
            ["ticket", "submit", "--priority", "5", "--request", "r"]
                .map(String::from)
                .into(),
        )
        .unwrap();
        assert_eq!(v["args"]["priority"], 5);
        assert_eq!(v["request"], "r");
        assert_eq!(v["op"], "ticket.submit")
    }
    #[test]
    fn audit_numbers_survive_transport() {
        // Timing samples from exported verification events must round-trip
        // through both the service and the client without changing a bit.
        let original = [0.48969008307904005_f64, 3.6263483749935403_f64];
        let data = serde_json::to_vec(&original).unwrap();
        let service = read(data.as_slice()).unwrap();
        let client = read(serde_json::to_vec(&service).unwrap().as_slice()).unwrap();
        assert_eq!(serde_json::to_vec(&client).unwrap(), data);
    }

    #[test]
    fn invalid() {
        assert!(parse(vec!["{".into()]).is_err());
        assert!(read("bad".as_bytes()).is_err())
    }
}
