//! Port of `engine/replay_bundle.py`: owner-controlled, content-addressed checkout comparisons for
//! a separate installation. Helper only (`economy_replay` calls it).
//!
//! `delivery_checks` is not ported yet: its `PYTHON`, `RUNTIME` and `SECRET` are `pending`, so
//! `environment`, `export` and `load` hand their request to Python until it lands.

use crate::py;
use mw_core::{canonical, sha256_hex};
use mw_store::{Error, FALLBACK, Store, require};
use serde_json::{Map, Value, json};
use std::path::{Path, PathBuf};

pub const LIMIT: usize = 24 << 20;
pub const ARMS: [&str; 3] = ["affected", "base", "candidate"];
pub const THRESHOLD: &str =
    "per-item queries to one, largest cart median improvement >=20%, no invariant failures";

/// `delivery_checks.PYTHON`.
fn python_image() -> Result<Value, Error> {
    Err(crate::pending("delivery_checks.PYTHON"))
}

/// `delivery_checks.RUNTIME`.
fn runtime() -> Result<Value, Error> {
    Err(crate::pending("delivery_checks.RUNTIME"))
}

/// `delivery_checks.SECRET.search(data)`.
fn secret(_data: &[u8]) -> Result<bool, Error> {
    Err(crate::pending("delivery_checks.SECRET"))
}

fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::value::getitem(d, key)
}

fn is_int(v: &Value) -> bool {
    matches!(v, Value::Number(n) if n.is_i64() || n.is_u64())
}

/// Python iteration of a value: list items, string characters or dict keys.
fn iterate(v: &Value) -> Result<Vec<Value>, Error> {
    match v {
        Value::Array(a) => Ok(a.clone()),
        Value::String(s) => Ok(s.chars().map(|ch| json!(ch.to_string())).collect()),
        Value::Object(m) => Ok(m.keys().map(|k| json!(k)).collect()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `set(v)`: hashed members, the first of equal values kept.
fn set(v: &Value) -> Result<Vec<Value>, Error> {
    let mut out = Vec::new();
    for x in iterate(v)? {
        if !py::value::member(&out, &x)? {
            out.push(x);
        }
    }
    Ok(out)
}

/// `a == b` for two Python sets.
fn same_set(a: &[Value], b: &[Value]) -> bool {
    a.len() == b.len() && a.iter().all(|x| b.iter().any(|y| py::eq(x, y)))
}

fn names(items: &[&str]) -> Vec<Value> {
    items.iter().map(|s| json!(s)).collect()
}

/// `len(v)`.
fn length(v: &Value) -> Result<usize, Error> {
    match v {
        Value::Array(a) => Ok(a.len()),
        Value::String(s) => Ok(py::len(s)),
        Value::Object(m) => Ok(m.len()),
        _ => Err(Error::raised("TypeError")),
    }
}

fn order(a: &Value, b: &Value) -> Result<std::cmp::Ordering, Error> {
    py::cmp(a, b).ok_or_else(|| Error::raised("TypeError"))
}

/// `validate(recipe, diag)`: a bounded, reproducible replay recipe.
pub fn validate(recipe: &Value, diag: &Value) -> Result<(), Error> {
    let sizes = item(recipe, "sizes")?;
    let delays = item(recipe, "latencies")?;
    let ok = valid_recipe(recipe, diag, sizes, delays)?;
    require(ok, "invalid_recipe", "")
}

fn valid_recipe(recipe: &Value, diag: &Value, sizes: &Value, delays: &Value) -> Result<bool, Error> {
    use std::cmp::Ordering::{Greater, Less};
    if !same_set(&set(recipe)?, &names(&["sizes", "latencies", "runs", "seed"])) {
        return Ok(false);
    }
    let Value::Array(size_list) = sizes else {
        return Ok(false);
    };
    if !(3..=8).contains(&size_list.len()) {
        return Ok(false);
    }
    for s in size_list {
        if !(is_int(s) && s.as_i64().is_some_and(|i| (1..=128).contains(&i))) {
            return Ok(false);
        }
    }
    if set(sizes)?.len() != size_list.len() || !py::contains(sizes, &json!(1)) {
        return Ok(false);
    }
    if order(py::extreme(size_list, true)?, &json!(10))? == Less {
        return Ok(false);
    }
    if !py::contains(sizes, item(diag, "size")?) {
        return Ok(false);
    }
    let Value::Array(delay_list) = delays else {
        return Ok(false);
    };
    if !(2..=3).contains(&delay_list.len()) {
        return Ok(false);
    }
    for x in delay_list {
        let number = matches!(x, Value::Number(_));
        if !(number && order(&json!(0), x)? != Greater && order(x, &json!(3))? != Greater) {
            return Ok(false);
        }
    }
    if set(delays)?.len() != delay_list.len() || !py::contains(delays, &json!(0)) {
        return Ok(false);
    }
    if order(py::extreme(delay_list, true)?, &json!(0.5))? == Less {
        return Ok(false);
    }
    let runs = item(recipe, "runs")?;
    if !(is_int(runs) && runs.as_i64().is_some_and(|r| (3..=10).contains(&r))) {
        return Ok(false);
    }
    let seed = item(recipe, "seed")?;
    Ok(is_int(seed) && seed.as_i64().is_some_and(|s| s.unsigned_abs() < 1 << 53))
}

/// The digest of an installed source file (`digest(path.read_bytes())`).
fn source_digest(c: &Store, name: &str) -> Result<String, Error> {
    let bytes = std::fs::read(c.root.join(name)).map_err(|e| py::value::os_error(&e))?;
    Ok(sha256_hex(&bytes))
}

/// `environment(c)`: the verifier, adapter, generator and policy a replay must match.
pub fn environment(c: &Store) -> Result<Value, Error> {
    let image = python_image()?;
    let isolation = runtime()?;
    let mut order = names(&ARMS);
    order.extend(names(&ARMS).into_iter().rev());
    Ok(json!({
        "image": image,
        "isolation": isolation,
        "verifier": source_digest(c, "engine/economy_replay.py")?,
        "adapter": source_digest(c, "engine/economy_peer.py")?,
        "peer_command": ["python3", "/tmp/peer.py"],
        "boundary": "separate filesystems and PID namespaces, shared loopback only",
        "generator": source_digest(c, "engine/economy_probe.py")?,
        "policy": source_digest(c, "engine/replay_bundle.py")?,
        "command": ["python3", "probe.py", "<canonical recipe>"],
        "order": order,
        "threshold": THRESHOLD,
    }))
}

/// `references(comparison)`: every blob a comparison bundle carries.
pub fn references(comparison: &Value) -> Result<Vec<Value>, Error> {
    let spec = item(comparison, "spec")?;
    let mut refs = Vec::new();
    let mut add = |x: Value| -> Result<(), Error> {
        if !py::value::member(&refs, &x)? {
            refs.push(x);
        }
        Ok(())
    };
    add(item(spec, "probe")?.clone())?;
    add(item(spec, "peer")?.clone())?;
    let Value::Object(source) = item(spec, "source")? else {
        return Err(Error::raised("AttributeError"));
    };
    for v in source.values() {
        add(v.clone())?;
    }
    for v in iterate(item(comparison, "evidence")?)? {
        add(v)?;
    }
    Ok(refs)
}

const B64: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

/// `base64.b64encode(data).decode("ascii")`.
pub fn b64encode(data: &[u8]) -> String {
    let mut out = String::with_capacity(data.len().div_ceil(3) * 4);
    for chunk in data.chunks(3) {
        let n = chunk.len();
        let b = [chunk[0], *chunk.get(1).unwrap_or(&0), *chunk.get(2).unwrap_or(&0)];
        let v = (u32::from(b[0]) << 16) | (u32::from(b[1]) << 8) | u32::from(b[2]);
        for i in 0..4 {
            if i <= n {
                out.push(B64[((v >> (18 - 6 * i)) & 63) as usize] as char);
            } else {
                out.push('=');
            }
        }
    }
    out
}

/// `binascii.Error`, a ValueError subclass, as the controller reports it.
fn binascii_error() -> Error {
    Error {
        code: "invalid_input".into(),
        message: "Error".into(),
        exception: Some("Error".into()),
    }
}

/// `base64.b64decode(s, validate=True)`: strict alphabet and padding, trailing bits ignored.
pub fn b64decode_strict(s: &Value) -> Result<Vec<u8>, Error> {
    let Value::String(s) = s else {
        return Err(Error::raised("TypeError"));
    };
    if !s.is_ascii() {
        return Err(Error::raised("ValueError"));
    }
    let b = s.as_bytes();
    let value = |c: u8| B64.iter().position(|&x| x == c).map(|p| p as u32);
    let data_len = b.iter().take_while(|&&c| c != b'=').count();
    let pads = b.len() - data_len;
    if b[..data_len].iter().any(|&c| value(c).is_none())
        || b[data_len..].iter().any(|&c| c != b'=')
        || pads > 2
        || b.len() % 4 != 0
        || (pads > 0 && data_len % 4 + pads != 4)
    {
        return Err(binascii_error());
    }
    let mut out = Vec::with_capacity(data_len / 4 * 3 + 2);
    for chunk in b[..data_len].chunks(4) {
        let mut v = 0u32;
        for (i, &c) in chunk.iter().enumerate() {
            v |= value(c).unwrap_or(0) << (18 - 6 * i);
        }
        let bytes = [(v >> 16) as u8, (v >> 8) as u8, v as u8];
        out.extend_from_slice(&bytes[..chunk.len() - 1]);
    }
    Ok(out)
}

/// `os.path.realpath(path)` (non-strict): links resolved where they exist, the rest lexical.
pub fn realpath(path: &str) -> Result<String, Error> {
    let mut rest: Vec<Option<String>> = path.split('/').rev().map(|s| Some(s.to_string())).collect();
    let mut part_count = rest.len();
    let mut current = if path.starts_with('/') {
        "/".to_string()
    } else {
        std::env::current_dir()
            .map_err(|e| py::value::os_error(&e))?
            .to_string_lossy()
            .into_owned()
    };
    let mut seen: std::collections::HashMap<String, Option<String>> = Default::default();
    while part_count > 0 {
        let Some(name) = rest.pop() else { break };
        let Some(name) = name else {
            if let Some(Some(link)) = rest.pop() {
                seen.insert(link, Some(current.clone()));
            }
            continue;
        };
        part_count -= 1;
        if name.is_empty() || name == "." {
            continue;
        }
        if name == ".." {
            let cut = current.rfind('/').unwrap_or(0);
            current = if cut == 0 {
                "/".into()
            } else {
                current[..cut].to_string()
            };
            continue;
        }
        let newpath = if current == "/" {
            format!("/{name}")
        } else {
            format!("{current}/{name}")
        };
        let meta = match std::fs::symlink_metadata(&newpath) {
            Ok(m) => m,
            Err(_) => {
                current = newpath;
                continue;
            }
        };
        if !meta.file_type().is_symlink() {
            current = newpath;
            continue;
        }
        if let Some(cached) = seen.get(&newpath) {
            match cached {
                Some(resolved) => {
                    current = resolved.clone();
                    continue;
                }
                None => {
                    // A symlink loop: keep the link itself.
                    current = newpath;
                    continue;
                }
            }
        }
        let Ok(target) = std::fs::read_link(&newpath) else {
            current = newpath;
            continue;
        };
        let target = target.to_string_lossy().into_owned();
        if target.starts_with('/') {
            current = "/".into();
        }
        seen.insert(newpath.clone(), None);
        rest.push(Some(newpath));
        rest.push(None);
        let parts: Vec<Option<String>> = target.split('/').rev().map(|s| Some(s.to_string())).collect();
        part_count += parts.len();
        rest.extend(parts);
    }
    Ok(current)
}

/// `str(Path(p))`: collapse repeated and `.` separators; keep exactly two leading slashes.
fn pathlib(p: &str) -> String {
    let lead = if p.starts_with("//") && !p.starts_with("///") {
        "//"
    } else if p.starts_with('/') {
        "/"
    } else {
        ""
    };
    let parts: Vec<&str> = p.split('/').filter(|s| !s.is_empty() && *s != ".").collect();
    let joined = format!("{lead}{}", parts.join("/"));
    if joined.is_empty() { ".".into() } else { joined }
}

/// `PurePath(a).is_relative_to(b)` for absolute paths.
fn relative_to(a: &str, b: &Path) -> bool {
    Path::new(a).starts_with(b)
}

/// A private temporary file in `dir`, as `tempfile.NamedTemporaryFile(dir=...)` makes it.
fn temporary(dir: &Path) -> Result<(PathBuf, std::fs::File), Error> {
    use std::os::unix::fs::OpenOptionsExt;
    const CHARS: &[u8] = b"abcdefghijklmnopqrstuvwxyz0123456789_";
    for _ in 0..10000 {
        let mut random = [0u8; 8];
        if let Ok(mut f) = std::fs::File::open("/dev/urandom") {
            use std::io::Read;
            let _ = f.read_exact(&mut random);
        }
        let name: String = random
            .iter()
            .map(|b| CHARS[*b as usize % CHARS.len()] as char)
            .collect();
        let path = dir.join(format!("tmp{name}"));
        match std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create_new(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(&path)
        {
            Ok(f) => return Ok((path, f)),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(py::value::os_error(&e)),
        }
    }
    Err(Error::raised("FileExistsError"))
}

/// `export(c, a)`: write a private comparison bundle. Refuse overwrite. A detached digest must
/// travel by a trusted channel.
pub fn export(c: &Store, a: &Value) -> Result<Value, Error> {
    require(
        same_set(&set(a)?, &names(&["bundle", "output"])),
        "invalid_export",
        "",
    )?;
    let comp = c.need_value("comparison", item(a, "bundle")?)?;
    let complete = !py::eq(item(&comp, "state")?, &json!("running")) && {
        let env = environment(c)?;
        py::eq(comp.get("environment").unwrap_or(&Value::Null), &env)
    };
    require(complete, "incomplete_bundle", "")?;
    let mut objects = Map::new();
    for reference in references(&comp)? {
        let Value::String(h) = &reference else {
            return Err(Error::raised("TypeError"));
        };
        let data = c.read_artifact(h)?;
        require(!secret(&data)?, "sensitive", "")?;
        objects.insert(h.clone(), json!(b64encode(&data)));
    }
    let package = json!({"schema": 1, "origin": c.instance, "comparison": comp, "objects": objects});
    let raw = canonical(&package).map_err(|_| Error::raised("ValueError"))?;
    require(raw.len() <= LIMIT, "input_limit", "")?;
    let sha = sha256_hex(raw.as_bytes());
    let Value::String(output) = item(a, "output")? else {
        return Err(Error::raised("TypeError"));
    };
    let path = pathlib(output);
    let home = std::fs::canonicalize(&c.home).map_err(|e| py::value::os_error(&e))?;
    require(
        path.starts_with('/') && !relative_to(&realpath(&path)?, &home),
        "external_path_required",
        "",
    )?;
    let target = Path::new(&path);
    let parent = target.parent().unwrap_or(Path::new("/"));
    let (tmp, mut file) = temporary(parent)?;
    let written = (|| -> Result<(), Error> {
        use std::io::Write;
        file.write_all(raw.as_bytes())
            .map_err(|e| py::value::os_error(&e))?;
        file.sync_all().map_err(|e| py::value::os_error(&e))?;
        match std::fs::hard_link(&tmp, target) {
            Ok(()) => Ok(()),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                Err(Error::new("destination_exists", ""))
            }
            Err(e) => Err(py::value::os_error(&e)),
        }
    })();
    drop(file);
    let _ = std::fs::remove_file(&tmp);
    written?;
    let spec = item(&comp, "spec")?;
    let data = json!({
        "bundle": item(&comp, "id")?, "sha256": sha, "bytes": raw.len(),
        "project": item(item(spec, "diagnostic")?, "project")?,
        "classification": "private source and evidence",
    });
    let Value::Object(data) = data else {
        unreachable!()
    };
    c.put("replay_export", &sha, &data, None)
}

/// `load(c, a)`: re-evaluate a bundle on an isolated installation without importing authority.
/// Returns the comparison spec and the provenance of the imported report.
pub fn load(c: &Store, a: &Value) -> Result<(Value, Value), Error> {
    require(
        same_set(&set(a)?, &names(&["file", "sha256"])),
        "immutable_bundle",
        "",
    )?;
    let Value::String(file) = item(a, "file")? else {
        return Err(Error::raised("TypeError"));
    };
    let path = pathlib(file);
    let absolute = path.starts_with('/');
    let regular = absolute && {
        let meta = std::fs::symlink_metadata(&path).map_err(|e| py::value::os_error(&e))?;
        meta.file_type().is_file()
    };
    require(regular, "invalid_bundle_file", "")?;
    let raw = {
        use std::io::Read;
        use std::os::unix::fs::OpenOptionsExt;
        let mut stream = std::fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(&path)
            .map_err(|e| py::value::os_error(&e))?;
        let meta = stream.metadata().map_err(|e| py::value::os_error(&e))?;
        require(
            meta.file_type().is_file() && meta.len() <= LIMIT as u64,
            "input_limit",
            "",
        )?;
        let mut raw = Vec::new();
        (&mut stream)
            .take(LIMIT as u64 + 1)
            .read_to_end(&mut raw)
            .map_err(|e| py::value::os_error(&e))?;
        raw
    };
    require(
        raw.len() <= LIMIT && py::eq(&json!(sha256_hex(&raw)), item(a, "sha256")?),
        "bundle_mismatch",
        "",
    )?;
    let package = match py::json::loads(&raw) {
        Ok(v) => v,
        Err(py::json::Loads::Invalid(name)) => return Err(Error::raised(name)),
        Err(py::json::Loads::Unrepresentable) => {
            return Err(Error::new(FALLBACK, "bundle outside Rust's exact JSON range"));
        }
    };
    let same = canonical(&package).map_err(|_| Error::raised("ValueError"))?.as_bytes() == raw;
    require(
        same && py::eq(item(&package, "schema")?, &json!(1)),
        "invalid_bundle",
        "",
    )?;
    let comp = item(&package, "comparison")?;
    let objects = item(&package, "objects")?;
    let spec = item(comp, "spec")?;
    let env = environment(c)?;
    let unchanged = py::eq(item(comp, "environment")?, &env)
        && py::eq(item(spec, "image")?, &python_image()?)
        && py::eq(item(spec, "threshold")?, &json!(THRESHOLD))
        && py::eq(item(spec, "probe")?, &env["generator"])
        && py::eq(item(spec, "peer")?, &env["adapter"]);
    require(unchanged, "environment_changed", "")?;
    let complete = {
        let source = set(item(spec, "source")?)?;
        let refs = set(item(spec, "refs")?)?;
        same_set(&source, &refs)
            && same_set(&refs, &names(&ARMS))
            && same_set(&set(objects)?, &references(comp)?)
            && {
                let mut raws = Vec::new();
                for s in iterate(item(comp, "samples")?)? {
                    if contains(&s, "raw")? {
                        raws.push(item(&s, "raw")?.clone());
                    }
                }
                py::eq(item(comp, "evidence")?, &Value::Array(raws))
            }
    };
    require(complete, "incomplete_bundle", "")?;
    validate(item(spec, "recipe")?, item(spec, "diagnostic")?)?;
    let Value::Object(objects) = objects else {
        return Err(Error::raised("AttributeError"));
    };
    let mut decoded = Vec::new();
    for (reference, encoded) in objects {
        let data = b64decode_strict(encoded)?;
        let ok = sha256_hex(&data) == *reference && data.len() <= 2 << 20 && !secret(&data)?;
        require(ok, "object_mismatch", "")?;
        decoded.push(data);
    }
    for data in &decoded {
        c.blob(data)?;
    }
    // Never accept an imported pass as a local proof or dispatch it into the local queue.
    let provenance = json!({
        "origin": item(&package, "origin")?, "bundle": item(comp, "id")?, "sha256": item(a, "sha256")?,
        "reported": item(comp, "state")?, "original_evidence": item(comp, "evidence")?,
    });
    Ok((spec.clone(), provenance))
}

/// `key in s` for a sample (a dict in practice).
fn contains(s: &Value, key: &str) -> Result<bool, Error> {
    match s {
        Value::Object(m) => Ok(m.contains_key(key)),
        Value::Array(a) => Ok(a.iter().any(|x| x.as_str() == Some(key))),
        Value::String(t) => Ok(t.contains(key)),
        _ => Err(Error::raised("TypeError")),
    }
}

#[cfg(test)]
mod tests {
    //! `validate`, `b64decode_strict`, `b64encode` and `realpath` against outcomes recorded from
    //! Python 3.14 (`replay_bundle.validate`, `base64`, `os.path.realpath`).
    use super::*;

    fn outcome(r: Result<Value, Error>) -> Value {
        match r {
            Ok(v) => json!({"ok": v}),
            Err(e) => match e.exception {
                Some(name) => json!({"raised": name}),
                None => json!({"error": e.code}),
            },
        }
    }

    #[test]
    fn recipes_validate_as_python() {
        let cases: Value = serde_json::from_str(RECIPES).unwrap();
        for case in cases.as_array().unwrap() {
            let got = outcome(validate(&case[0], &case[1]).map(|()| Value::Null));
            assert_eq!(got, case[2], "{}", case);
        }
    }

    #[test]
    fn base64_matches_python() {
        let cases: Value = serde_json::from_str(BASE64).unwrap();
        for case in cases.as_array().unwrap() {
            let got = outcome(b64decode_strict(&case[0]).map(|d| json!(sha256_hex(&d))));
            assert_eq!(got, case[1], "{}", case[0]);
        }
        for n in 0..40u8 {
            let data: Vec<u8> = (0..n).map(|i| i.wrapping_mul(37).wrapping_add(n)).collect();
            assert_eq!(b64decode_strict(&json!(b64encode(&data))).unwrap(), data);
        }
        assert_eq!(b64encode(b"ABCD"), "QUJDRA==");
    }

    #[test]
    fn paths_resolve_as_python() {
        let base = std::env::temp_dir().join(format!("mw-realpath-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(base.join("real/sub")).unwrap();
        std::os::unix::fs::symlink(base.join("real"), base.join("link")).unwrap();
        std::os::unix::fs::symlink("sub/../..", base.join("real/up")).unwrap();
        std::os::unix::fs::symlink("loop2", base.join("loop1")).unwrap();
        std::os::unix::fs::symlink("loop1", base.join("loop2")).unwrap();
        let root = std::fs::canonicalize(&base).unwrap();
        let root = root.to_string_lossy();
        let b = base.to_string_lossy();
        for (input, want) in [
            (format!("{b}/link/sub/x"), format!("{root}/real/sub/x")),
            (format!("{b}/link/up/link"), format!("{root}/real")),
            (format!("{b}/missing/../link//./sub"), format!("{root}/real/sub")),
            (format!("{b}/loop1/x"), format!("{root}/loop1/x")),
            ("/".to_string(), "/".to_string()),
            ("/..".to_string(), "/".to_string()),
        ] {
            assert_eq!(realpath(&input).unwrap(), want, "{input}");
        }
        let _ = std::fs::remove_dir_all(&base);
        assert_eq!(pathlib("//a//b/./c/"), "//a/b/c");
        assert_eq!(pathlib("///a"), "/a");
        assert_eq!(pathlib(""), ".");
    }

    /// `[recipe, diag, outcome]` recorded from `replay_bundle.validate`.
    const RECIPES: &str = include_str!("../../vectors/replay_bundle_validate.json");
    /// `[input, outcome]` recorded from `base64.b64decode(s, validate=True)` (sha256 of the bytes).
    const BASE64: &str = include_str!("../../vectors/replay_bundle_base64.json");
}
