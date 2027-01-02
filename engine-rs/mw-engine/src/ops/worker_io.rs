//! `engine/worker_io.py`: one bounded writable workspace for native and external workers.
//! Helper-only: `agents.py` runs a worker through `exchange` and copies its answer and files with
//! `receive`.
//!
//! `exchange` keeps Python's wall-clock and monotonic deadlines (`time.time()`,
//! `time.monotonic()`), not the engine clock, as Python does. Tar archives are read with
//! `pylib::tarfile`, a port of the read path of Python's `tarfile`.

use crate::py;
use crate::pylib::tarfile::{Archive, Fail, Member, parts};
use mw_store::{Error, require};
use serde_json::Value;
use std::ffi::OsStr;
use std::os::fd::{AsRawFd, RawFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::OnceLock;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// Keep stderr separate so that client diagnostics cannot become product files.
/// Pass argv verbatim. Neither commands nor paths are built from source text.
pub const WRAPPER: &str = "
set -eu
mkdir /tmp/work
cp -R /seed/. /tmp/work/
cd /tmp/work
rc=0
\"$@\" >/tmp/answer || rc=$?
cd /tmp
rm -rf work/_known.md
tar -cf - answer work
exit \"$rc\"
";

/// The default `source_limit` of `exchange` and `receive`: 96 MiB.
pub const SOURCE_LIMIT: i128 = 96 << 20;

/// `select.PIPE_BUF`.
#[cfg(target_os = "macos")]
const PIPE_BUF: usize = 512;
#[cfg(not(target_os = "macos"))]
const PIPE_BUF: usize = 4096;

/// `time.monotonic()` as seconds from a fixed origin.
fn monotonic() -> f64 {
    static ORIGIN: OnceLock<Instant> = OnceLock::new();
    ORIGIN.get_or_init(Instant::now).elapsed().as_secs_f64()
}

/// `time.time()`.
fn wall() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn os_error(e: &std::io::Error) -> Error {
    py::value::os_error(e)
}

/// `delivery_checks.remove(name)`.
fn remove(name: &str) -> Result<(), Error> {
    super::delivery_checks::remove(name, None)
}

/// `delivery_checks.PRIVATE.search(path)`.
fn private(path: &str) -> Result<bool, Error> {
    Ok(super::delivery_checks::PRIVATE.is_match(path))
}

/// What the drain loop saw: stdout, the first 12,000 bytes of stderr.
struct Streams {
    out: Vec<u8>,
    err: Vec<u8>,
}

/// `Popen.wait(timeout)`: check once, then poll with Python's growing delay.
fn wait(child: &mut Child, timeout: f64) -> Result<Option<i32>, Error> {
    let end = monotonic() + timeout;
    let mut delay = 0.0005f64;
    loop {
        if let Some(status) = child.try_wait().map_err(|e| os_error(&e))? {
            return Ok(Some(code(status)));
        }
        let remaining = end - monotonic();
        if remaining <= 0.0 {
            return Ok(None);
        }
        delay = (delay * 2.0).min(remaining).min(0.05);
        std::thread::sleep(Duration::from_secs_f64(delay));
    }
}

/// `Popen.returncode`: the exit status, or minus the signal that ended the child.
fn code(status: std::process::ExitStatus) -> i32 {
    match status.code() {
        Some(c) => c,
        None => -status.signal().unwrap_or(0),
    }
}

/// `os.write` and `os.read`, retried on EINTR as Python does.
fn write_fd(fd: RawFd, data: &[u8]) -> std::io::Result<usize> {
    loop {
        // SAFETY: `data` is a valid buffer of `data.len()` bytes; `fd` is an open pipe we own.
        #[allow(unsafe_code)]
        let n = unsafe { libc::write(fd, data.as_ptr().cast(), data.len()) };
        if n >= 0 {
            return Ok(n as usize);
        }
        let e = std::io::Error::last_os_error();
        if e.kind() != std::io::ErrorKind::Interrupted {
            return Err(e);
        }
    }
}

fn read_fd(fd: RawFd, size: usize) -> std::io::Result<Vec<u8>> {
    let mut buf = vec![0u8; size];
    loop {
        // SAFETY: `buf` holds `size` writable bytes; `fd` is an open pipe we own.
        #[allow(unsafe_code)]
        let n = unsafe { libc::read(fd, buf.as_mut_ptr().cast(), size) };
        if n >= 0 {
            buf.truncate(n as usize);
            return Ok(buf);
        }
        let e = std::io::Error::last_os_error();
        if e.kind() != std::io::ErrorKind::Interrupted {
            return Err(e);
        }
    }
}

/// Seconds. Less than this is a clock that was set right.
pub const ASLEEP: f64 = 30.0;

/// When `exchange` began, by both clocks.
#[derive(Clone, Copy)]
struct Began {
    wall: f64,
    monotonic: f64,
}

/// `over()`: the monotonic clock stands still while the machine sleeps. Then the run was cut
/// off, and did not take too long. With `away` the machine that ran it is lost.
fn over(began: Began, end: f64, away: bool) -> Error {
    let at = monotonic();
    if wall() - began.wall - (at - began.monotonic) < ASLEEP || at >= end {
        return Error::new("agent_timeout", "");
    }
    Error::new(if away { "worker_lost" } else { "stale_attempt" }, "")
}

/// The drain loop of `exchange`, inside its `try`.
fn drain(
    child: &mut Child,
    payload: &[u8],
    (began, end): (Began, f64),
    deadline: &Value,
    cap: i128,
    s: &mut Streams,
    away: bool,
) -> Result<i32, Error> {
    // `deadline - time.time()`: a TypeError for anything but a number, inside the `try`.
    let deadline = py::Num::of(deadline)?.float();
    let mut stdin = child.stdin.take();
    // With `away` the container ends when stdin does, so stdin stays open until the end.
    let mut _kept = None;
    let mut stdout = child.stdout.take();
    let mut stderr = child.stderr.take();
    let mut data = payload;
    while stdin.is_some() || stdout.is_some() || stderr.is_some() {
        let left = (end - monotonic()).min(deadline - wall());
        if left <= 0.0 {
            return Err(over(began, end, away));
        }
        let mut fds: Vec<libc::pollfd> = Vec::new();
        let mut which: Vec<u8> = Vec::new();
        if let Some(p) = &stdin {
            fds.push(libc::pollfd {
                fd: p.as_raw_fd(),
                events: libc::POLLOUT,
                revents: 0,
            });
            which.push(0);
        }
        if let Some(p) = &stdout {
            fds.push(libc::pollfd {
                fd: p.as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            });
            which.push(1);
        }
        if let Some(p) = &stderr {
            fds.push(libc::pollfd {
                fd: p.as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            });
            which.push(2);
        }
        // `selectors` rounds the timeout up to whole milliseconds.
        let ms = (left * 1e3).ceil().min(f64::from(i32::MAX)) as i32;
        // SAFETY: `fds` is a valid array of `fds.len()` pollfd structures.
        #[allow(unsafe_code)]
        let n = unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as libc::nfds_t, ms) };
        if n < 0 {
            let e = std::io::Error::last_os_error();
            if e.kind() == std::io::ErrorKind::Interrupted {
                continue;
            }
            return Err(os_error(&e));
        }
        for (pfd, w) in fds.iter().zip(&which) {
            if pfd.revents == 0 {
                continue;
            }
            if *w == 0 {
                let fd = pfd.fd;
                let chunk = &data[..data.len().min(PIPE_BUF)];
                match write_fd(fd, chunk) {
                    Ok(n) => data = &data[n..],
                    Err(e) if e.kind() == std::io::ErrorKind::BrokenPipe => data = &[],
                    Err(e) => return Err(os_error(&e)),
                }
                if !data.is_empty() {
                    continue;
                }
                if away {
                    _kept = stdin.take();
                    continue;
                }
                stdin = None;
            } else {
                let chunk = read_fd(pfd.fd, 65536).map_err(|e| os_error(&e))?;
                if !chunk.is_empty() {
                    if *w == 1 {
                        s.out.extend_from_slice(&chunk);
                        require((s.out.len() as i128) < cap, "invalid_output", "")?;
                    } else if s.err.len() < 12000 {
                        let room = 12000 - s.err.len();
                        s.err.extend_from_slice(&chunk[..chunk.len().min(room)]);
                    }
                    continue;
                }
                if *w == 1 {
                    stdout = None;
                } else {
                    stderr = None;
                }
            }
        }
    }
    let left = (end - monotonic()).min(deadline - wall());
    match wait(child, left)? {
        Some(rc) => Ok(rc),
        None => Err(over(began, end, away)),
    }
}

/// Drain both pipes while writing stdin. Bound logs even if the worker never exits.
/// `env` replaces the whole environment, as Python's `env=` does. With `away` the container is on
/// another machine: it ends when stdin does, so that stays open until the end.
#[allow(clippy::too_many_arguments)]
pub fn exchange(
    cmd: &[String],
    name: Option<&str>,
    env: &[(String, String)],
    cwd: &Path,
    payload: &[u8],
    budget: &Value,
    source_limit: i128,
    away: bool,
) -> Result<(Vec<u8>, Option<&'static str>), Error> {
    let named = name.filter(|n| !n.is_empty());
    let deadline = py::value::getitem(budget, "expires")?;
    let remaining = py::Num::of(py::value::getitem(budget, "remaining_seconds")?)?.float();
    let began = Began {
        wall: wall(),
        monotonic: monotonic(),
    };
    let end = began.monotonic + remaining;
    let (program, args) = cmd
        .split_first()
        .ok_or_else(|| Error::raised("IndexError"))?;
    let mut command = Command::new(program);
    command
        .args(args)
        .env_clear()
        .envs(env.iter().map(|(k, v)| (k, v)))
        .current_dir(cwd)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    // SAFETY: setsid is async-signal-safe and touches no memory of the parent (start_new_session).
    #[allow(unsafe_code)]
    unsafe {
        command.pre_exec(|| {
            if libc::setsid() < 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let mut child = command.spawn().map_err(|e| {
        // `str(e)` of the OSError `Popen` raises names the program.
        let mut err = os_error(&e);
        if let Some(n) = e.raw_os_error() {
            // SAFETY: strerror returns a pointer to a static, NUL-terminated message.
            #[allow(unsafe_code)]
            let text = unsafe { std::ffi::CStr::from_ptr(libc::strerror(n)) };
            err.message = format!(
                "[Errno {n}] {}: {}",
                text.to_string_lossy(),
                py::repr(&Value::String(program.clone()))
            );
        }
        err
    })?;
    let cap = if named.is_some() {
        source_limit + (32 << 20)
    } else {
        4 << 20
    };
    let mut streams = Streams {
        out: Vec::new(),
        err: Vec::new(),
    };
    let rc = match drain(
        &mut child,
        payload,
        (began, end),
        deadline,
        cap,
        &mut streams,
        away,
    ) {
        Ok(rc) => rc,
        Err(e) => {
            if matches!(child.try_wait(), Ok(None)) {
                // SAFETY: killpg on the child's own session and process group.
                #[allow(unsafe_code)]
                unsafe {
                    libc::killpg(child.id() as libc::pid_t, libc::SIGKILL);
                }
                let _ = child.wait();
            }
            if let Some(n) = named.filter(|_| !away) {
                remove(n)?;
            }
            return Err(e);
        }
    };
    let Streams { out, err } = streams;
    if away {
        let cut = &err[..err.len().min(300)];
        require(
            !super::reach::GONE.contains(&rc) && rc >= 0,
            "worker_lost",
            &String::from_utf8_lossy(cut),
        )?;
    }
    if rc != 0 {
        let reason = err.to_ascii_lowercase();
        let has = |x: &[u8]| reason.windows(x.len()).any(|w| w == x);
        if has(b"no space left on device") || has(b"disk quota exceeded") {
            return Err(Error::new("storage_budget", ""));
        }
        if [&b"rate limit"[..], b"quota", b"usage limit"]
            .iter()
            .any(|x| has(x))
        {
            if named.is_some() && !out.is_empty() {
                return Ok((out, Some("quota")));
            }
            return Err(Error::new("quota", ""));
        }
        if [&b"login"[..], b"authentication", b"unauthorized"]
            .iter()
            .any(|x| has(x))
        {
            return Err(Error::new("reauthenticate", ""));
        }
        if named.is_some() && !out.is_empty() {
            return Ok((out, Some("failed")));
        }
        return Err(Error::new("agent_failed", format!("exit {rc}")));
    }
    Ok((out, None))
}

/// Python's `except (OSError, tarfile.TarError, ValueError, OverflowError, RecursionError)` around
/// `receive`: the handled failures become invalid_output, everything else escapes as raised.
fn invalid(e: Error) -> Error {
    let handled = match e.exception.as_deref() {
        None => false,
        Some(name) => {
            matches!(
                name,
                "OSError"
                    | "FileExistsError"
                    | "FileNotFoundError"
                    | "PermissionError"
                    | "IsADirectoryError"
                    | "NotADirectoryError"
                    | "ValueError"
                    | "OverflowError"
                    | "RecursionError"
                    | "TarError"
            )
        }
    };
    if handled {
        Error::new("invalid_output", "")
    } else {
        e
    }
}

fn tar(f: Fail) -> Error {
    match f {
        Fail::Tar => Error::raised("TarError"),
        Fail::Recursion => Error::raised("RecursionError"),
        Fail::Raised(name) => Error::raised(name),
    }
}

/// Copy only plain files to a new private tree. Never unpack archive metadata.
/// `paths` maps each workspace name to its directory, as Python's dict.
pub fn receive(
    payload: &[u8],
    paths: &[(String, PathBuf)],
    limit: i128,
    source_limit: i128,
) -> Result<Vec<u8>, Error> {
    receive_inner(payload, paths, limit, source_limit).map_err(invalid)
}

fn receive_inner(
    payload: &[u8],
    paths: &[(String, PathBuf)],
    limit: i128,
    source_limit: i128,
) -> Result<Vec<u8>, Error> {
    let mut answer: Option<Vec<u8>> = None;
    let mut total: i128 = 0;
    let mut archive = Archive::open(payload).map_err(tar)?;
    let mut index = 0usize;
    while let Some(entry) = archive.next_member().map_err(tar)? {
        let parts = parts(&entry.name);
        require(
            index < 50000
                && !parts.is_empty()
                && !parts.iter().any(|p| *p == b"..")
                && 0 <= entry.size
                && entry.size <= limit,
            "unsafe_file",
            "",
        )?;
        index += 1;
        if entry.name == b"answer" {
            require(
                answer.is_none() && entry.isfile() && entry.size < 4 << 20 && !entry.issparse(),
                "invalid_output",
                "",
            )?;
            answer = Some(archive.read_data(&entry).map_err(tar)?);
            continue;
        }
        let root = paths
            .iter()
            .find(|(k, _)| parts.len() > 1 && k.as_bytes() == parts[1]);
        require(
            parts[0] == b"work" && (parts.len() == 1 || root.is_some()),
            "scope",
            "",
        )?;
        if entry.isdir() {
            continue;
        }
        let ok = entry.isfile() && !entry.issparse() && parts.len() > 2 && {
            let joined = parts[2..].join(&b'/');
            !private(&String::from_utf8_lossy(&joined))?
        };
        require(ok, "unsafe_file", "")?;
        total = total.saturating_add(entry.size);
        require(total <= limit, "storage_budget", "")?;
        require(total <= source_limit, "workspace_limit", "")?;
        let Some((_, base)) = root else {
            return Err(Error::raised("KeyError"));
        };
        write_member(&mut archive, &entry, base, &parts[2..])?;
    }
    answer.ok_or_else(|| Error::new("invalid_output", ""))
}

fn write_member(
    archive: &mut Archive,
    entry: &Member,
    base: &Path,
    rest: &[&[u8]],
) -> Result<(), Error> {
    use std::io::Write;
    use std::os::unix::fs::PermissionsExt;
    let mut dst = base.to_path_buf();
    for p in rest {
        dst.push(OsStr::from_bytes(p));
    }
    if let Some(parent) = dst.parent() {
        std::fs::create_dir_all(parent).map_err(|e| os_error(&e))?;
    }
    if dst.as_os_str().as_bytes().contains(&0) {
        return Err(Error::raised("ValueError"));
    }
    let mut f = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&dst)
        .map_err(|e| os_error(&e))?;
    let data = archive.read_data(entry).map_err(tar)?;
    f.write_all(&data).map_err(|e| os_error(&e))?;
    drop(f);
    let mode = if entry.mode & 0o111 != 0 {
        0o755
    } else {
        0o644
    };
    std::fs::set_permissions(&dst, std::fs::Permissions::from_mode(mode)).map_err(|e| os_error(&e))
}
