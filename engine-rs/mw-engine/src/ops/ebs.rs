//! `engine/ebs.py`, the part the engine uses: `encrypted(home)`, the check that a factory's home
//! lies on the root-attested encrypted EBS mount of this kernel boot. Helper only.
//!
//! The rest of ebs.py (`identity`, `attachment`, `select_device`, `discover`, `initialize_allowed`,
//! `existing`, `prepare` and its `__main__`) is the first-boot and per-boot attestation program.
//! scripts/aws_bootstrap.sh installs it from the cloud-init bundle (scripts/factory_cloud.py) and
//! runs it as root with the host's python3, before any Millwright platform is installed and from a
//! systemd unit at every boot. It stays a shipped Python file with that bundle.

use crate::py::json::loads;
use crate::py::text::{split, strip};
use serde_json::{Map, Value, json};
use std::io::Read;
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

pub const ROOT: &str = "/srv/millwright";
pub const PROOF: &str = "/run/millwright-ebs.json";
pub const BOOT: &str = "/proc/sys/kernel/random/boot_id";

/// Every failure `encrypted` catches (OSError, ValueError, TypeError, KeyError, RuntimeError,
/// SubprocessError) is the same answer: not attested.
struct Refused;

impl From<std::io::Error> for Refused {
    fn from(_: std::io::Error) -> Self {
        Refused
    }
}

fn require(condition: bool) -> Result<(), Refused> {
    if condition { Ok(()) } else { Err(Refused) }
}

/// `re.fullmatch(VOLUME, volume)`: "vol-" and 17 lowercase hex digits.
fn volume_id(s: &str) -> bool {
    s.len() == 21
        && s.starts_with("vol-")
        && s[4..]
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// `command(*args)`: `subprocess.check_output(args, text=True, timeout=30).strip()`, standard
/// input and error inherited.
fn command(args: &[&str]) -> Result<String, Refused> {
    let mut child = Command::new(args[0])
        .args(&args[1..])
        .stdin(Stdio::inherit())
        .stderr(Stdio::inherit())
        .stdout(Stdio::piped())
        .spawn()?;
    let mut out = child.stdout.take().ok_or(Refused)?;
    let reader = std::thread::spawn(move || {
        let mut b = Vec::new();
        let _ = out.read_to_end(&mut b);
        b
    });
    let deadline = Instant::now() + Duration::from_secs(30);
    let status = loop {
        match child.try_wait()? {
            Some(status) => break status,
            None if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(10)),
            None => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(Refused);
            }
        }
    };
    let stdout = reader.join().map_err(|_| Refused)?;
    require(status.success())?;
    let text = String::from_utf8(stdout).map_err(|_| Refused)?;
    Ok(strip(&text).to_string())
}

/// `mount_info(path)`.
fn mount_info(path: &Path) -> Result<Map<String, Value>, Refused> {
    let path = path.to_str().ok_or(Refused)?;
    let text = command(&[
        "findmnt",
        "-n",
        "-o",
        "TARGET,SOURCE,FSROOT,ID,MAJ:MIN,FSTYPE",
        "-T",
        path,
    ])?;
    let fields = split(&text);
    let [target, source, root, mount_id, number, fs] = fields[..] else {
        return Err(Refused);
    };
    require(target == ROOT && root == "/" && fs == "ext4")?;
    let mut info = Map::new();
    info.insert("device".into(), json!(source));
    info.insert("mount_id".into(), json!(mount_id));
    info.insert("number".into(), json!(number));
    Ok(info)
}

/// `check_serial(device, volume)`.
fn check_serial(device: &str, volume: &Value) -> Result<(), Refused> {
    // re.fullmatch(r"/dev/(nvme[0-9]+)n1", device)
    let name = device
        .strip_prefix("/dev/")
        .and_then(|d| d.strip_suffix("n1"))
        .filter(|d| {
            d.strip_prefix("nvme")
                .is_some_and(|n| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()))
        })
        .ok_or(Refused)?;
    let volume = volume.as_str().ok_or(Refused)?;
    require(volume_id(volume))?;
    let serial = std::fs::read(Path::new("/sys/class/nvme").join(name).join("serial"))?;
    let serial = String::from_utf8(serial).map_err(|_| Refused)?;
    require(strip(&serial) == volume.replace('-', ""))
}

/// `os.major(dev)` and `os.minor(dev)`.
fn device_number(dev: u64) -> String {
    if cfg!(target_os = "linux") {
        let major = ((dev >> 8) & 0xfff) | ((dev >> 32) & !0xfff);
        let minor = (dev & 0xff) | ((dev >> 12) & !0xff);
        format!("{major}:{minor}")
    } else {
        let dev = dev as u32;
        format!("{}:{}", (dev >> 24) & 0xff, dev & 0xff_ffff)
    }
}

/// `mounted(path, volume)`.
fn mounted(path: &Path, volume: &Value) -> Result<Value, Refused> {
    let mut info = mount_info(path)?;
    let device = info["device"].as_str().unwrap_or_default().to_string();
    check_serial(&device, volume)?;
    let dev = std::fs::metadata(path)?.dev();
    require(info["number"] == json!(device_number(dev)))?;
    let boot = String::from_utf8(std::fs::read(BOOT)?).map_err(|_| Refused)?;
    info.insert("boot".into(), json!(strip(&boot)));
    info.insert("volume".into(), volume.clone());
    info.insert("encrypted".into(), json!(true));
    Ok(Value::Object(info))
}

/// `protected(meta)`: a small root-owned regular file nobody else may write, with one link.
fn protected(meta: &std::fs::Metadata) -> bool {
    meta.file_type().is_file()
        && meta.uid() == 0
        && meta.mode() & 0o022 == 0
        && meta.nlink() == 1
        && meta.size() <= 2048
}

/// `attested(proof, current)`.
fn attested(proof: &Value, current: &Value) -> bool {
    proof.get("encrypted") == Some(&json!(true)) && crate::py::eq(proof, current)
}

/// `encrypted(home)`: require a root attestation for this exact mount in this kernel boot.
pub fn encrypted(home: &Path) -> bool {
    let check = || -> Result<bool, Refused> {
        let resolved = std::fs::canonicalize(home)?;
        if !resolved.starts_with(ROOT) || !protected(&std::fs::symlink_metadata(PROOF)?) {
            return Ok(false);
        }
        let text = std::fs::read(PROOF)?;
        let text = String::from_utf8(text).map_err(|_| Refused)?;
        let proof = loads(text.as_bytes()).map_err(|_| Refused)?;
        let volume = match &proof {
            Value::Object(m) => m.get("volume").ok_or(Refused)?.clone(),
            _ => return Err(Refused),
        };
        Ok(attested(&proof, &mounted(home, &volume)?))
    };
    check().unwrap_or(false)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn serials_and_numbers() {
        assert!(volume_id("vol-0123456789abcdef0"));
        assert!(!volume_id("vol-0123456789ABCDEF0"));
        assert!(!volume_id("vol-0123456789abcdef"));
        assert!(check_serial("/dev/sda1", &json!("vol-0123456789abcdef0")).is_err());
        assert!(check_serial("/dev/nvmen1", &json!("vol-0123456789abcdef0")).is_err());
        assert!(check_serial("/dev/nvme1n1", &json!(5)).is_err());
        if cfg!(target_os = "linux") {
            assert_eq!(device_number(0x10302), "259:2");
        }
        // A home outside /srv/millwright is never attested.
        assert!(!encrypted(&std::env::temp_dir()));
    }
}
