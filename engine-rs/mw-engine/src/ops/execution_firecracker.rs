//! Port of `engine/execution_firecracker.py`: the optional Linux KVM adapter for a dedicated offline
//! verifier. No host Docker calls. Helper-only: `execution` calls `host`, `seal` and `launch`.
//!
//! The guest payload (`GUEST`: `execution_guest.py` and the Python modules it imports, plus
//! `execution_boot.sh`) runs inside the VM and stays as shipped files (PORTING.md, "What stays
//! Python"); this module only reads and packs them, as Python does. Python's module `ROOT` is the
//! installed package's `engine` folder, passed here as `package`.
//!
//! Dependency `sha2` (=0.10.9): `hashlib.file_digest` streams kit files of up to 2 GiB.

use super::delivery_checks as checks;
use super::embedded::os_error;
use crate::py;
use crate::pylib::re::Regex;
use mw_core::{canonical, digest};
use mw_store::{Error, require, uid};
use serde_json::{Map, Value, json};
use std::fs;
use std::io::Read;
use std::os::fd::AsRawFd;
use std::os::unix::fs::{DirBuilderExt, FileTypeExt, MetadataExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::LazyLock;
use std::time::{Duration, Instant};

pub const KIT: &str = "/opt/millwright/firecracker";
pub const FILES: &[&str] = &["firecracker", "vmlinux", "initrd", "root.tar", "modules"];
pub const GUEST: &[&str] = &[
    "execution_guest.py",
    "core.py",
    "delivery_checks.py",
    "delivery_inputs.py",
    "quality_assets.py",
];
pub const MAX_INPUT: u64 = 128 << 20;

fn kit_dir() -> PathBuf {
    PathBuf::from(KIT)
}

fn io(e: std::io::Error, path: Option<&Path>) -> Error {
    os_error(&e, path)
}

/// `launch`'s `guard(artifact)`, called before the guest starts and with its evidence.
pub type Guard<'a> = &'a mut dyn FnMut(&str) -> Result<(), Error>;

/// `os.uname()`: sysname, nodename, release and machine.
pub fn uname() -> (String, String, String, String) {
    #[allow(unsafe_code)]
    // SAFETY: uname fills a zeroed struct it owns; every field is a NUL-terminated C string.
    unsafe {
        let mut u: libc::utsname = std::mem::zeroed();
        if libc::uname(&mut u) != 0 {
            return Default::default();
        }
        let field = |f: &[libc::c_char]| {
            std::ffi::CStr::from_ptr(f.as_ptr())
                .to_string_lossy()
                .into_owned()
        };
        (
            field(&u.sysname),
            field(&u.nodename),
            field(&u.release),
            field(&u.machine),
        )
    }
}

/// `os.geteuid()`.
pub fn geteuid() -> u32 {
    #[allow(unsafe_code)]
    // SAFETY: geteuid has no preconditions and cannot fail.
    unsafe {
        libc::geteuid()
    }
}

/// `os.access(path, mode)`.
pub fn access(path: &Path, mode: libc::c_int) -> bool {
    use std::os::unix::ffi::OsStrExt;
    let Ok(c) = std::ffi::CString::new(path.as_os_str().as_bytes()) else {
        return false;
    };
    #[allow(unsafe_code)]
    // SAFETY: `c` is a valid NUL-terminated path for the duration of the call.
    unsafe {
        libc::access(c.as_ptr(), mode) == 0
    }
}

/// `st_mtime_ns` / `st_ctime_ns`.
fn nanos(seconds: i64, nsec: i64) -> i128 {
    i128::from(seconds) * 1_000_000_000 + i128::from(nsec)
}

fn int128(n: i128) -> Result<Value, Error> {
    i64::try_from(n)
        .map(|n| json!(n))
        .map_err(|_| Error::raised("OverflowError"))
}

/// `host()`: readiness only. Qualification also seals content and executes a probe.
pub fn host() -> Result<String, Error> {
    let (system, _, release, machine) = uname();
    require(
        system == "Linux" && geteuid() != 0,
        "dedicated_linux_user_required",
        "",
    )?;
    let kvm = Path::new("/dev/kvm");
    let char_device = || -> Result<bool, Error> {
        let st = fs::symlink_metadata(kvm).map_err(|e| io(e, Some(kvm)))?;
        Ok(st.file_type().is_char_device())
    };
    require(
        kvm.exists() && char_device()? && access(kvm, libc::R_OK | libc::W_OK),
        "kvm_required",
        "",
    )?;
    let root = kit_dir();
    let mut chain: Vec<PathBuf> = root.ancestors().skip(1).map(Path::to_path_buf).collect();
    chain.push(root.clone());
    for directory in &chain {
        let st = fs::symlink_metadata(directory).map_err(|e| io(e, Some(directory)))?;
        require(
            st.file_type().is_dir() && st.uid() == 0 && st.mode() & 0o022 == 0,
            "unsafe_kit",
            "",
        )?;
    }
    let mut files = Map::new();
    for name in FILES {
        let path = root.join(name);
        let st = fs::symlink_metadata(&path).map_err(|e| io(e, Some(&path)))?;
        require(
            st.file_type().is_file()
                && st.uid() == 0
                && st.mode() & 0o6022 == 0
                && st.nlink() == 1
                && 0 < st.size()
                && st.size() <= 1 << 31
                && access(&path, libc::R_OK),
            "unsafe_kit",
            "",
        )?;
        files.insert(
            (*name).to_string(),
            json!([
                st.dev(),
                st.ino(),
                st.size(),
                int128(nanos(st.mtime(), st.mtime_nsec()))?,
                int128(nanos(st.ctime(), st.ctime_nsec()))?,
            ]),
        );
    }
    require(
        access(&root.join("firecracker"), libc::X_OK),
        "unsafe_kit",
        "",
    )?;
    let boot_id = Path::new("/proc/sys/kernel/random/boot_id");
    let boot = fs::read(boot_id).map_err(|e| io(e, Some(boot_id)))?;
    let boot = py::decode(&boot)?.replace("\r\n", "\n").replace('\r', "\n");
    digest(&json!([files, geteuid(), machine, release, boot]))
        .map_err(|_| Error::raised("ValueError"))
}

/// `hashlib.file_digest(f, "sha256").hexdigest()` for one file.
pub fn file_sha256(file: &mut fs::File) -> Result<String, Error> {
    use sha2::Digest;
    let mut hasher = sha2::Sha256::new();
    let mut buf = vec![0u8; 1 << 18];
    loop {
        let n = match file.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => n,
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(io(e, None)),
        };
        hasher.update(&buf[..n]);
    }
    Ok(hasher
        .finalize()
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect())
}

/// `seal()`: the host readiness key and the content digest of every kit file.
pub fn seal() -> Result<Value, Error> {
    let key = host()?;
    let mut files = Map::new();
    for name in FILES {
        let path = kit_dir().join(name);
        let mut f = fs::File::open(&path).map_err(|e| io(e, Some(&path)))?;
        files.insert((*name).to_string(), json!(file_sha256(&mut f)?));
    }
    require(host()? == key, "kit_changed", "")?;
    Ok(json!({"host": key, "files": files}))
}

/// Append one newc member, as `boot`'s inner `append`.
fn append(buf: &mut Vec<u8>, name: &[u8], data: &[u8], mode: u32) {
    let pad = |buf: &mut Vec<u8>, to: usize| buf.resize(buf.len().div_ceil(to) * to, 0);
    pad(buf, 4);
    let fields: [u64; 13] = [
        1,
        u64::from(mode),
        0,
        0,
        1,
        0,
        data.len() as u64,
        0,
        0,
        0,
        0,
        name.len() as u64 + 1,
        0,
    ];
    buf.extend_from_slice(b"070701");
    for k in fields {
        buf.extend_from_slice(format!("{k:08x}").as_bytes());
    }
    buf.extend_from_slice(name);
    buf.push(0);
    pad(buf, 4);
    buf.extend_from_slice(data);
}

/// The initramfs `boot` builds from an initrd and the guest entry point.
pub fn initramfs(initrd: Vec<u8>, entry: &[u8]) -> Vec<u8> {
    let mut buf = initrd;
    append(
        &mut buf,
        b"mw-init",
        entry,
        crate::pylib::modes::S_IFREG | 0o755,
    );
    append(&mut buf, b"TRAILER!!!", b"", 0);
    buf.resize(buf.len().div_ceil(512) * 512, 0);
    buf
}

/// `boot()`: append the installed guest entry point to a Linux initramfs as a newc member.
pub fn boot(package: &Path) -> Result<Vec<u8>, Error> {
    let initrd_path = kit_dir().join("initrd");
    let initrd = fs::read(&initrd_path).map_err(|e| io(e, Some(&initrd_path)))?;
    let entry_path = package.join("engine").join("execution_boot.sh");
    let entry = fs::read(&entry_path).map_err(|e| io(e, Some(&entry_path)))?;
    Ok(initramfs(initrd, &entry))
}

/// Remaining seconds until `deadline` (negative once past).
fn remaining(deadline: Instant) -> f64 {
    let now = Instant::now();
    if deadline >= now {
        (deadline - now).as_secs_f64()
    } else {
        -(now - deadline).as_secs_f64()
    }
}

/// `select` on one descriptor: whether it became readable within `timeout` seconds.
fn readable(fd: i32, timeout: f64) -> Result<bool, Error> {
    let mut poll = libc::pollfd {
        fd,
        events: libc::POLLIN,
        revents: 0,
    };
    let ms = (timeout.max(0.0) * 1000.0).ceil().min(f64::from(i32::MAX)) as libc::c_int;
    loop {
        #[allow(unsafe_code)]
        // SAFETY: `poll` points at one valid pollfd for the duration of the call.
        let rc = unsafe { libc::poll(&mut poll, 1, ms) };
        if rc >= 0 {
            return Ok(rc > 0);
        }
        let e = std::io::Error::last_os_error();
        if e.kind() != std::io::ErrorKind::Interrupted {
            return Err(io(e, None));
        }
    }
}

/// `command(directory, deadline)`: bound the serial stream, reap the VMM on every path and never
/// retry implicitly.
pub fn command(directory: &Path, deadline: Instant) -> Result<Vec<u8>, Error> {
    let (mut reader, writer) = std::io::pipe().map_err(|e| io(e, None))?;
    let program = kit_dir().join("firecracker");
    let mut child = Command::new(&program)
        .args(["--no-api", "--config-file", "vm.json"])
        .current_dir(directory)
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .stdin(Stdio::null())
        .stdout(writer.try_clone().map_err(|e| io(e, None))?)
        .stderr(writer)
        .spawn()
        .map_err(|e| io(e, Some(&program)))?;
    let outcome = (|| -> Result<Vec<u8>, Error> {
        let mut output = Vec::new();
        let mut block = vec![0u8; 65536];
        loop {
            let left = remaining(deadline);
            require(
                left > 0.0 && readable(reader.as_raw_fd(), left)?,
                "executor_unavailable",
                "guest timeout",
            )?;
            let n = loop {
                match reader.read(&mut block) {
                    Ok(n) => break n,
                    Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                    Err(e) => return Err(io(e, None)),
                }
            };
            if n == 0 {
                break;
            }
            output.extend_from_slice(&block[..n]);
            require(output.len() <= 3 << 20, "excess_output", "")?;
        }
        // child.wait(timeout=max(0, deadline - monotonic())): TimeoutExpired past the deadline.
        let until = Instant::now() + Duration::from_secs_f64(remaining(deadline).max(0.0));
        let status = loop {
            if let Some(status) = child.try_wait().map_err(|e| io(e, None))? {
                break status;
            }
            if Instant::now() >= until {
                return Err(Error::raised("TimeoutExpired"));
            }
            std::thread::sleep(Duration::from_millis(5));
        };
        require(status.code() == Some(0), "executor_unavailable", "")?;
        Ok(output)
    })();
    // finally: kill and reap a VMM that is still running.
    if matches!(child.try_wait(), Ok(None)) {
        let _ = child.kill();
        let _ = child.wait();
    }
    drop(reader);
    // Popen.__exit__ waits for the process.
    let _ = child.wait();
    outcome
}

/// `base64.b64decode(s, validate=True)`: only the alphabet, with correct final padding.
static STRICT: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?"));
static SHA256: LazyLock<Regex> = LazyLock::new(|| Regex::new("[a-f0-9]{64}"));

fn value_error() -> Error {
    Error::raised("ValueError")
}

fn b64decode_strict(data: &[u8]) -> Result<Vec<u8>, Error> {
    let text = std::str::from_utf8(data).map_err(|_| value_error())?;
    require(text.is_ascii() && STRICT.fullmatch(text).is_some(), "", "")
        .map_err(|_| value_error())?;
    checks::b64decode(text)
}

/// `str(uuid.UUID(text, version=version))`; ValueError when `UUID` rejects the text.
pub fn uuid_str(text: &str, version: Option<u32>) -> Result<String, Error> {
    let hex = text.replace("urn:", "").replace("uuid:", "");
    let hex = hex.trim_matches(|c| c == '{' || c == '}').replace('-', "");
    require(hex.chars().count() == 32, "", "").map_err(|_| value_error())?;
    let (negative, mut n) = python_int16(&hex)?;
    require(!negative || n == 0, "", "").map_err(|_| value_error())?;
    if let Some(version) = version {
        n &= !(0xc000u128 << 48);
        n |= 0x8000u128 << 48;
        n &= !(0xf000u128 << 64);
        n |= u128::from(version) << 76;
    }
    let h = format!("{n:032x}");
    Ok(format!(
        "{}-{}-{}-{}-{}",
        &h[..8],
        &h[8..12],
        &h[12..16],
        &h[16..20],
        &h[20..]
    ))
}

/// `str(uuid.UUID(text, version=4)) == text`.
fn canonical_uuid4(text: &str) -> Result<bool, Error> {
    Ok(uuid_str(text, Some(4))? == text)
}

/// `int(text, 16)` for 32 characters: whitespace, a sign, a `0x` prefix and single underscores
/// between digits are accepted, as Python accepts them. (Non-ASCII digits, which Python also
/// accepts, read as invalid here; a canonical UUID never contains them.)
fn python_int16(text: &str) -> Result<(bool, u128), Error> {
    let t = py::strip(text);
    let (negative, t) = match t.as_bytes().first() {
        Some(b'-') => (true, &t[1..]),
        Some(b'+') => (false, &t[1..]),
        _ => (false, t),
    };
    let t = t
        .strip_prefix("0x")
        .or_else(|| t.strip_prefix("0X"))
        .map(|rest| rest.strip_prefix('_').unwrap_or(rest))
        .unwrap_or(t);
    let ok = !t.is_empty()
        && !t.starts_with('_')
        && !t.ends_with('_')
        && !t.contains("__")
        && t.chars().all(|c| c.is_ascii_hexdigit() || c == '_');
    require(ok, "", "").map_err(|_| value_error())?;
    let n = u128::from_str_radix(&t.replace('_', ""), 16).map_err(|_| value_error())?;
    Ok((negative, n))
}

/// `bytes.splitlines()`: `\n`, `\r` and `\r\n` end lines.
fn byte_lines(raw: &[u8]) -> Vec<&[u8]> {
    let mut lines = Vec::new();
    let mut start = 0;
    let mut i = 0;
    while i < raw.len() {
        match raw[i] {
            b'\n' => {
                lines.push(&raw[start..i]);
                start = i + 1;
            }
            b'\r' => {
                lines.push(&raw[start..i]);
                if raw.get(i + 1) == Some(&b'\n') {
                    i += 1;
                }
                start = i + 1;
            }
            _ => {}
        }
        i += 1;
    }
    if start < raw.len() {
        lines.push(&raw[start..]);
    }
    lines
}

fn occurrences(haystack: &[u8], needle: &[u8]) -> usize {
    let mut n = 0;
    let mut i = 0;
    while i + needle.len() <= haystack.len() {
        if &haystack[i..i + needle.len()] == needle {
            n += 1;
            i += needle.len();
        } else {
            i += 1;
        }
    }
    n
}

/// `data.decode(json.detect_encoding(data))`: the text `json.loads` reads from bytes. Every
/// decoding failure is a ValueError (UnicodeDecodeError).
fn json_text(data: &[u8]) -> Result<String, Error> {
    let utf8 = |b: &[u8]| {
        std::str::from_utf8(b)
            .map(str::to_string)
            .map_err(|_| value_error())
    };
    let (body, unit, big): (&[u8], usize, bool) = if data.starts_with(&[0, 0, 0xfe, 0xff]) {
        (&data[4..], 4, true)
    } else if data.starts_with(&[0xff, 0xfe, 0, 0]) {
        (&data[4..], 4, false)
    } else if data.starts_with(&[0xfe, 0xff]) {
        (&data[2..], 2, true)
    } else if data.starts_with(&[0xff, 0xfe]) {
        (&data[2..], 2, false)
    } else if data.starts_with(&[0xef, 0xbb, 0xbf]) {
        return utf8(&data[3..]);
    } else if data.len() >= 4 && data[0] == 0 {
        (data, if data[1] != 0 { 2 } else { 4 }, true)
    } else if data.len() >= 4 && data[1] == 0 {
        (
            data,
            if data[2] != 0 || data[3] != 0 { 2 } else { 4 },
            false,
        )
    } else if data.len() == 2 && data[0] == 0 {
        (data, 2, true)
    } else if data.len() == 2 && data[1] == 0 {
        (data, 2, false)
    } else {
        return utf8(data);
    };
    require(body.len() % unit == 0, "", "").map_err(|_| value_error())?;
    if unit == 2 {
        let units: Vec<u16> = body
            .chunks(2)
            .map(|c| {
                if big {
                    u16::from_be_bytes([c[0], c[1]])
                } else {
                    u16::from_le_bytes([c[0], c[1]])
                }
            })
            .collect();
        return String::from_utf16(&units).map_err(|_| value_error());
    }
    body.chunks(4)
        .map(|c| {
            let n = if big {
                u32::from_be_bytes([c[0], c[1], c[2], c[3]])
            } else {
                u32::from_le_bytes([c[0], c[1], c[2], c[3]])
            };
            char::from_u32(n).ok_or_else(value_error)
        })
        .collect()
}

/// Whether JSON text holds `NaN`, `Infinity` or a float literal too large for a double outside
/// its strings: values `canonical()` refuses.
fn nonfinite(text: &str) -> bool {
    let mut chars = text.chars().peekable();
    let mut in_string = false;
    while let Some(ch) = chars.next() {
        if in_string {
            match ch {
                '\\' => {
                    chars.next();
                }
                '"' => in_string = false,
                _ => {}
            }
            continue;
        }
        match ch {
            '"' => in_string = true,
            'N' | 'I' => return true,
            '-' | '0'..='9' => {
                let mut literal = String::from(ch);
                while let Some(&next) = chars.peek() {
                    if next.is_ascii_digit() || matches!(next, '.' | 'e' | 'E' | '+' | '-') {
                        literal.push(next);
                        chars.next();
                    } else {
                        break;
                    }
                }
                if literal.contains(['.', 'e', 'E'])
                    && literal.parse::<f64>().is_ok_and(|f| f.is_infinite())
                {
                    return true;
                }
            }
            _ => {}
        }
    }
    false
}

/// `decode(raw, request)`: the one confirmed guest record on the serial console, as
/// `(rc, output, evidence)`. Malformed encodings raise ValueError, which `launch` reports as an
/// unavailable executor; well-formed but unconfirmed records are `unconfirmed_guest`.
pub fn decode(raw: &[u8], request: &Value) -> Result<(i64, String, Value), Error> {
    let unconfirmed = || Error::new("unconfirmed_guest", "");
    let rows: Vec<&[u8]> = byte_lines(raw)
        .into_iter()
        .filter(|b| b.starts_with(b"MW_GUEST "))
        .map(|b| &b[9..])
        .collect();
    require(
        rows.len() == 1 && occurrences(raw, b"MW_GUEST ") == 1,
        "unconfirmed_guest",
        "",
    )?;
    let data = b64decode_strict(rows[0])?;
    let r = match py::json::loads(&data) {
        Ok(v) => v,
        Err(py::json::Loads::Invalid(name)) => return Err(Error::raised(name)),
        // Python parses these: UTF-16 and UTF-32 text, non-finite floats and integers beyond 64
        // bits. A record that is not a dict, or whose canonical form cannot be the UTF-8 it came
        // in, or that holds an integer no field accepts, is unconfirmed; canonical() refuses NaN
        // and infinities first (ValueError).
        Err(py::json::Loads::Unrepresentable) => {
            let text = json_text(&data)?;
            if let Err(py::json::Loads::Invalid(_)) = py::json::loads_str(&text) {
                return Err(value_error());
            }
            let dict = text
                .trim_start_matches([' ', '\t', '\n', '\r'])
                .starts_with('{');
            if dict && nonfinite(&text) {
                return Err(value_error());
            }
            return Err(unconfirmed());
        }
    };
    let Value::Object(map) = &r else {
        return Err(unconfirmed());
    };
    let same = canonical(&r).map_err(|_| value_error())?.into_bytes() == data;
    let keys: Vec<&str> = map
        .keys()
        .map(String::as_str)
        .filter(|k| *k != "stderr")
        .collect();
    let expected = [
        "request", "image", "rc", "boot", "daemon", "output", "clean",
    ];
    let shape = same && keys.len() == expected.len() && expected.iter().all(|k| keys.contains(k));
    require(shape, "unconfirmed_guest", "")?;
    let wanted = digest(request).map_err(|_| value_error())?;
    let rc = map["rc"]
        .as_i64()
        .filter(|_| map["rc"].is_i64() || map["rc"].is_u64());
    let ok = map["request"] == json!(wanted)
        && map["image"] == json!(checks::PYTHON)
        && map["clean"] == Value::Bool(true)
        && rc.is_some_and(|rc| (0..=255).contains(&rc))
        && map["output"].as_str().is_some_and(|o| o.len() <= 1 << 20);
    require(ok, "unconfirmed_guest", "")?;
    if let Some(meta) = map.get("stderr") {
        let fine = py::truthy(py::get(request, "stdin", &Value::Null)?)
            && meta.as_object().is_some_and(|m| {
                m.len() == 2
                    && m.get("bytes").is_some_and(|b| {
                        b.as_i64()
                            .is_some_and(|n| b.is_i64() && 0 < n && n <= 1 << 20)
                    })
                    && m.get("sha256")
                        .and_then(Value::as_str)
                        .is_some_and(|s| SHA256.fullmatch(s).is_some())
            });
        require(fine, "unconfirmed_guest", "")?;
    }
    for k in ["boot", "daemon"] {
        let Some(text) = map[k].as_str() else {
            return Err(unconfirmed());
        };
        require(canonical_uuid4(text)?, "unconfirmed_guest", "")?;
    }
    require(map["boot"] != map["daemon"], "unconfirmed_guest", "")?;
    let mut rest = map.clone();
    let rc = rest
        .shift_remove("rc")
        .and_then(|v| v.as_i64())
        .unwrap_or(0);
    let output = rest
        .shift_remove("output")
        .and_then(|v| v.as_str().map(str::to_string))
        .unwrap_or_default();
    Ok((rc, output, Value::Object(rest)))
}

/// `base64.b64encode(b).decode()`.
fn b64encode(data: &[u8]) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for chunk in data.chunks(3) {
        let b = [
            chunk[0],
            *chunk.get(1).unwrap_or(&0),
            *chunk.get(2).unwrap_or(&0),
        ];
        let n = (u32::from(b[0]) << 16) | (u32::from(b[1]) << 8) | u32::from(b[2]);
        for i in 0..4 {
            if i <= chunk.len() {
                out.push(ALPHABET[(n >> (18 - 6 * i) & 63) as usize] as char);
            } else {
                out.push('=');
            }
        }
    }
    out
}

/// Whether `e` is one of the exceptions `launch` reports as an unavailable executor:
/// OSError, ValueError, SubprocessError or RecursionError.
fn unavailable(e: &Error) -> bool {
    ["OSError", "ValueError", "SubprocessError", "RecursionError"]
        .iter()
        .any(|cls| py::raised(e, cls))
}

/// A private directory, as `tempfile.TemporaryDirectory(prefix=prefix)` creates it.
pub fn temporary_directory(prefix: &str) -> Result<PathBuf, Error> {
    let base = checks::gettempdir()?;
    for _ in 0..100 {
        let mut bytes = [0u8; 8];
        fs::File::open("/dev/urandom")
            .and_then(|mut f| f.read_exact(&mut bytes))
            .map_err(|e| io(e, None))?;
        const NAMES: &[u8] = b"abcdefghijklmnopqrstuvwxyz0123456789_";
        let name: String = bytes
            .iter()
            .map(|b| NAMES[usize::from(*b) % NAMES.len()] as char)
            .collect();
        let path = base.join(format!("{prefix}{name}"));
        match fs::DirBuilder::new().mode(0o700).create(&path) {
            Ok(()) => return Ok(path),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(io(e, Some(&path))),
        }
    }
    Err(Error::raised("FileExistsError"))
}

/// `launch(kit, artifact, policy, argv, cwd, stdin, deadline, *, guard=None)`: boot one sealed
/// guest for one command and return `(rc, output, evidence)`.
#[allow(clippy::too_many_arguments)]
pub fn launch(
    package: &Path,
    kit: &Value,
    artifact: &Path,
    policy: &Value,
    argv: &Value,
    cwd: &Value,
    stdin: &[u8],
    deadline: Instant,
    guard: Option<Guard>,
) -> Result<(i64, String, Value), Error> {
    require(
        checks::image(policy)? == checks::PYTHON && stdin.len() <= 1 << 20,
        "unsupported_guest",
        "",
    )?;
    let expected_host = || -> Result<Value, Error> { Ok(py::item(kit, "host")?.clone()) };
    let attempt = (|| -> Result<(i64, String, Value), Error> {
        require(
            json!(host()?) == expected_host()?,
            "executor_unavailable",
            "requalify this machine",
        )?;
        let size = fs::metadata(artifact)
            .map_err(|e| io(e, Some(artifact)))?
            .len();
        require(size <= MAX_INPUT, "artifact_size", "")?;
        let source = fs::read(artifact).map_err(|e| io(e, Some(artifact)))?;
        // `image(policy)` above already required a dict.
        let mut kept = Map::new();
        for k in [
            "timeout",
            "check_memory_mib",
            "check_scratch_mib",
            "check_scratch_exec",
        ] {
            if let Some(v) = policy.as_object().and_then(|m| m.get(k)) {
                kept.insert(k.to_string(), v.clone());
            }
        }
        let request = json!({
            "nonce": uid(), "artifact": mw_core::sha256_hex(&source), "argv": argv, "cwd": cwd,
            "stdin": b64encode(stdin), "policy": kept,
        });
        let mut payload: Vec<(String, i64, Vec<u8>)> = Vec::new();
        for name in GUEST {
            let path = package.join("engine").join(name);
            let data = fs::read(&path).map_err(|e| io(e, Some(&path)))?;
            payload.push(((*name).to_string(), 0o444, data));
        }
        let request_text = canonical(&request).map_err(|_| value_error())?;
        payload.push(("artifact.tar".into(), 0o444, source));
        payload.push(("request.json".into(), 0o444, request_text.into_bytes()));
        let private = temporary_directory("mw-guest-")?;
        let inner = (|| -> Result<(i64, String, Value), Error> {
            let write = |name: &str, data: &[u8]| {
                let path = private.join(name);
                fs::write(&path, data).map_err(|e| io(e, Some(&path)))
            };
            write("request.tar", &checks::tar(&payload)?)?;
            write("initrd", &boot(package)?)?;
            let text = |p: PathBuf| p.to_string_lossy().into_owned();
            let drives: Vec<Value> = [
                ("image", kit_dir().join("root.tar")),
                ("modules", kit_dir().join("modules")),
                ("request", private.join("request.tar")),
            ]
            .into_iter()
            .map(|(name, path)| {
                json!({"drive_id": name, "path_on_host": text(path), "is_read_only": true,
                       "is_root_device": false})
            })
            .collect();
            let config = json!({
                "boot-source": {
                    "kernel_image_path": text(kit_dir().join("vmlinux")),
                    "initrd_path": text(private.join("initrd")),
                    "boot_args": "console=ttyS0 reboot=k panic=1 rdinit=/mw-init loglevel=1",
                },
                "machine-config": {"vcpu_count": 1, "mem_size_mib": 1536},
                "drives": drives,
            });
            write(
                "vm.json",
                canonical(&config).map_err(|_| value_error())?.as_bytes(),
            )?;
            if let Some(guard) = guard {
                guard(request["artifact"].as_str().unwrap_or_default())?;
            }
            require(
                json!(host()?) == expected_host()? && Instant::now() < deadline,
                "executor_unavailable",
                "",
            )?;
            decode(&command(&private, deadline)?, &request)
        })();
        // The temporary directory is removed on every path; a failed removal is an OSError.
        // A failed removal replaces any earlier error, as the `with` block's exit does.
        fs::remove_dir_all(&private).map_err(|e| io(e, Some(&private)))?;
        let result = inner?;
        require(
            !private.exists() && json!(host()?) == expected_host()? && Instant::now() < deadline,
            "executor_unavailable",
            "",
        )?;
        Ok(result)
    })();
    match attempt {
        Err(e) if unavailable(&e) => Err(Error::new(
            "executor_unavailable",
            "guest failed or returned invalid evidence",
        )),
        other => other,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, unhex, vectors};

    /// A vector's bytes: hex, or `{"segments": [[hex, count], ...], "sha256"}` for inputs past
    /// 1 MiB (gen_execution_inputs.compact), checked against the digest of the bytes Python used.
    fn input(v: &Value) -> Vec<u8> {
        if let Some(hex) = v.as_str() {
            return unhex(hex);
        }
        let mut out = Vec::new();
        for segment in v["segments"].as_array().unwrap() {
            let unit = unhex(segment[0].as_str().unwrap());
            for _ in 0..segment[1].as_u64().unwrap() {
                out.extend_from_slice(&unit);
            }
        }
        assert_eq!(mw_core::sha256_hex(&out), v["sha256"].as_str().unwrap());
        out
    }

    #[test]
    fn matches_python_vectors() {
        let mut large = 0;
        for case in vectors("execution_firecracker") {
            large += usize::from(case["args"][0].is_object());
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "decode" => {
                    decode(&input(&a[0]), &a[1]).map(|(rc, out, rest)| json!([rc, out, rest]))
                }
                "initramfs" => Ok(json!(mw_core::sha256_hex(&initramfs(
                    unhex(a[0].as_str().unwrap()),
                    &unhex(a[1].as_str().unwrap()),
                )))),
                "b64encode" => Ok(json!(b64encode(&unhex(a[0].as_str().unwrap())))),
                other => panic!("{other}"),
            };
            // launch reports ValueError from decode as an unavailable executor.
            let got = got.map_err(|e| {
                if unavailable(&e) {
                    Error::raised("ValueError")
                } else {
                    e
                }
            });
            check(&case, got);
        }
        assert_eq!(large, 2, "the two decode inputs past 1 MiB");
    }

    #[test]
    fn host_requires_a_dedicated_linux_user() {
        if uname().0 != "Linux" {
            assert_eq!(host().unwrap_err().code, "dedicated_linux_user_required");
        }
    }
}
