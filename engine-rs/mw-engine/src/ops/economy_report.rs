//! Port of `engine/economy_report.py`: replay original and affected release artifacts using
//! independent rendered checks. Helper only (`economy_learn` calls `report`).
//!
//! The browser driver `CHECK` is a JavaScript payload run by `node` with the installation's
//! Playwright; it is kept verbatim. Release artifacts are read as Python's `tarfile` reads an
//! uncompressed archive (plain headers here, pax and GNU headers through `pylib::tarfile`). An
//! archive whose outcome Rust cannot tell exactly (compressed, or a failure `pylib::tarfile` does
//! not classify) hands the request to Python before the first browser run.

use super::delivery_checks;
use crate::py;
use crate::pylib::json::{self as pyjson, J};
use crate::pylib::tarfile;
use mw_core::digest;
use mw_store::{Error, FALLBACK, Store, require, uid};
use serde_json::{Map, Value, json};

pub const CHECK: &str = "
let stage='launch', failed=false;
// On Linux, D-Bus messages that arrive while the browser starts can crash it. Starting containers sends such messages.
// It also tries every graphics driver of the machine, and a faulty one can hold it up. It draws with its own, which it names here itself.
const env=process.platform==='linux' ? {...process.env,DBUS_SESSION_BUS_ADDRESS:'disabled:',DBUS_SYSTEM_BUS_ADDRESS:'disabled:',VK_ICD_FILENAMES:'/nonexistent'} : process.env;
function crash(error){
 // Only the name of a known signal leaves the browser's log. A browser stopped for taking too long did not crash.
 if(error?.name==='TimeoutError') return;
 const [,number,name]=/Received signal (\\d+)|signal=(SIG[A-Z]+)/.exec(String(error?.message)) || [];
 const known=Object.entries(require('os').constants.signals).find(([key,value])=>key===name || value===Number(number));
 // Playwright itself kills a browser that it gives up on, so SIGKILL does not tell who did it.
 return known && known[0]!=='SIGKILL' && 'crash '+known[0];
}
function fail(error){
 if(failed) return; // Preserve the first failure even if browser cleanup also fails.
 failed=true;
 process.exitCode=1;
 const reason=stage==='launch' && crash(error) || (error?.name==='TimeoutError' ? 'timeout' : 'error');
 process.stdout.write('Browser replay '+reason+' at '+stage);
}
(async()=>{
 const {chromium}=require(process.argv[1]);
 const browser=await chromium.launch({env,chromiumSandbox:true,args:['--disable-background-networking','--host-resolver-rules=MAP * ~NOTFOUND']});
 const outputs={};
 try {
  stage='input';
  const {html,selector,property}=JSON.parse(require('fs').readFileSync(0,'utf-8'));
  for(const colorScheme of ['light','dark']){
   stage=colorScheme+'.context';
   const c=await browser.newContext({javaScriptEnabled:false,offline:true,serviceWorkers:'block',colorScheme});
   await c.route('**/*',r=>r.abort());
   const p=await c.newPage();
   stage=colorScheme+'.content';
   await p.setContent(html);
   stage=colorScheme+'.selection';
   // Sample once. The count and style must describe the same selection, even on a busy renderer.
   outputs[colorScheme]=await p.locator(selector).evaluateAll((nodes,key)=>({
     count:nodes.length,
     value:nodes.length===1 ? getComputedStyle(nodes[0]).getPropertyValue(key) : null
   }),property);
   stage=colorScheme+'.close';
   await c.close();
  }
 } catch(error) {fail(error)}
 finally {stage='close'; await browser.close()}
 if(!failed) console.log(JSON.stringify(outputs));
})().catch(fail);
";

fn item<'a>(d: &'a Value, key: &str) -> Result<&'a Value, Error> {
    py::value::getitem(d, key)
}

/// `d.get(key)` on a value Python requires to be a dict (AttributeError otherwise).
fn get<'a>(d: &'a Value, key: &str) -> Result<Option<&'a Value>, Error> {
    match d {
        Value::Object(m) => Ok(m.get(key)),
        _ => Err(Error::raised("AttributeError")),
    }
}

fn get_or<'a>(d: &'a Value, key: &str, default: &'a Value) -> Result<&'a Value, Error> {
    Ok(get(d, key)?.unwrap_or(default))
}

fn text(v: &Value) -> Result<&str, Error> {
    v.as_str().ok_or_else(|| Error::raised("TypeError"))
}

/// Python iteration: list items, string characters or dict keys.
fn iterate(v: &Value) -> Result<Vec<Value>, Error> {
    match v {
        Value::Array(a) => Ok(a.clone()),
        Value::String(s) => Ok(s.chars().map(|ch| json!(ch.to_string())).collect()),
        Value::Object(m) => Ok(m.keys().map(|k| json!(k)).collect()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `x in container` where the container may be any value (TypeError when Python refuses).
fn contains(container: &Value, x: &Value) -> Result<bool, Error> {
    match container {
        Value::Array(a) => Ok(a.iter().any(|i| py::eq(i, x))),
        Value::Object(m) => {
            py::value::hashable(x)?;
            Ok(x.as_str().is_some_and(|k| m.contains_key(k)))
        }
        Value::String(s) => match x {
            Value::String(sub) => Ok(s.contains(sub.as_str())),
            _ => Err(Error::raised("TypeError")),
        },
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

/// `dict(v)`: a copy of a dict, or a dict built from key/value pairs.
fn dict_of(v: &Value) -> Result<Map<String, Value>, Error> {
    match v {
        Value::Object(m) => Ok(m.clone()),
        Value::Array(_) | Value::String(_) => {
            let mut out = Map::new();
            for pair in iterate(v)? {
                let pair = match &pair {
                    Value::Array(p) => p.clone(),
                    Value::String(_) | Value::Object(_) => iterate(&pair)?,
                    _ => return Err(Error::raised("TypeError")),
                };
                if pair.len() != 2 {
                    return Err(Error::raised("ValueError"));
                }
                py::value::hashable(&pair[0])?;
                let Value::String(k) = &pair[0] else {
                    return Err(Error::new(FALLBACK, "a surface name that is not a string"));
                };
                out.insert(k.clone(), pair[1].clone());
            }
            Ok(out)
        }
        _ => Err(Error::raised("TypeError")),
    }
}

/// The member a release artifact holds at a path, as Python's `tarfile` finds it.
#[derive(Debug, PartialEq, Eq)]
enum Member {
    /// A regular file: where its data starts and its size.
    Found { offset: usize, size: u64 },
    /// No regular file by that name before the archive ends.
    Missing,
    /// Python raises this exception (`ReadError`).
    Raised(&'static str),
    /// An archive outside what this reader reproduces: Python must read it.
    Unsupported,
}

enum Header {
    Empty,
    Truncated,
    End,
    Invalid,
    Unsupported,
    Read { name: Vec<u8>, size: u64, kind: u8 },
}

/// `tarfile.nti` for octal fields: `Err(true)` where Python raises InvalidHeaderError,
/// `Err(false)` for spellings Python accepts that this reader leaves to Python.
fn nti(field: &[u8]) -> Result<u64, bool> {
    if matches!(field.first(), Some(0o200 | 0o377)) {
        return Err(false);
    }
    let field = field.split(|b| *b == 0).next().unwrap_or(&[]);
    if !field.is_ascii() {
        return Err(true);
    }
    let trimmed = field.trim_ascii();
    if trimmed.is_empty() {
        // `str.strip` also removes \x1c-\x1f; such a field is left to Python.
        return if field.iter().all(|b| b.is_ascii_whitespace()) {
            Ok(0)
        } else {
            Err(false)
        };
    }
    if trimmed.iter().all(|b| (b'0'..=b'7').contains(b)) {
        if trimmed.len() > 21 {
            return Err(false);
        }
        let mut n: u64 = 0;
        for b in trimmed {
            n = n * 8 + u64::from(b - b'0');
        }
        return Ok(n);
    }
    // Signs, underscores, a 0o prefix and other whitespace may be valid for `int(s, 8)`.
    let maybe_valid = trimmed
        .iter()
        .any(|b| matches!(b, b'+' | b'-' | b'_' | b'o' | b'O') || !b.is_ascii_graphic())
        || field
            .iter()
            .any(|b| (0x1c..=0x1f).contains(b) || *b == 0x0b);
    Err(!maybe_valid)
}

/// `TarInfo.frombuf` for one header block.
fn header(buf: &[u8]) -> Header {
    if buf.is_empty() {
        return Header::Empty;
    }
    if buf.len() != 512 {
        return Header::Truncated;
    }
    if buf.iter().all(|b| *b == 0) {
        return Header::End;
    }
    let chksum = match nti(&buf[148..156]) {
        Ok(n) => n,
        Err(true) => return Header::Invalid,
        Err(false) => return Header::Unsupported,
    };
    let unsigned: u64 = 256
        + buf[..148].iter().map(|b| u64::from(*b)).sum::<u64>()
        + buf[156..].iter().map(|b| u64::from(*b)).sum::<u64>();
    let signed: i64 = 256
        + buf[..148].iter().map(|b| i64::from(*b as i8)).sum::<i64>()
        + buf[156..].iter().map(|b| i64::from(*b as i8)).sum::<i64>();
    if chksum != unsigned && i64::try_from(chksum).ok() != Some(signed) {
        return Header::Invalid;
    }
    let mut size = 0;
    // mode, uid, gid, size, mtime, then devmajor and devminor, in Python's order.
    for (n, range) in [
        (0, 100..108),
        (1, 108..116),
        (2, 116..124),
        (3, 124..136),
        (4, 136..148),
        (5, 329..337),
        (6, 337..345),
    ] {
        match nti(&buf[range]) {
            Ok(v) if n == 3 => size = v,
            Ok(_) => {}
            Err(true) => return Header::Invalid,
            Err(false) => return Header::Unsupported,
        }
    }
    let nts = |field: &[u8]| field.split(|b| *b == 0).next().unwrap_or(&[]).to_vec();
    let mut name = nts(&buf[0..100]);
    let mut kind = buf[156];
    let prefix = nts(&buf[345..500]);
    if kind == 0 && name.ends_with(b"/") {
        kind = b'5';
    }
    if matches!(kind, b'x' | b'g' | b'X' | b'L' | b'K' | b'S') {
        return Header::Unsupported;
    }
    if kind == b'5' {
        while name.ends_with(b"/") {
            name.pop();
        }
    }
    if !prefix.is_empty() {
        let mut full = prefix;
        full.push(b'/');
        full.extend_from_slice(&name);
        name = full;
    }
    if kind == b'5' {
        while name.ends_with(b"/") {
            name.pop();
        }
    }
    Header::Read { name, size, kind }
}

/// `next((x for x in tarfile.open(fileobj=io.BytesIO(data)) if x.name == path and x.isfile()), None)`
/// for an uncompressed archive.
fn find(data: &[u8], path: &str) -> Member {
    let (mut offset, mut pos) = (0usize, 0usize);
    let mut first = true;
    loop {
        if !first && offset != pos {
            if offset > data.len() {
                return Member::Raised("ReadError");
            }
            pos = offset;
        }
        first = false;
        let start = pos.min(data.len());
        let buf = &data[start..(pos + 512).min(data.len())];
        pos += buf.len();
        let at_start = offset == 0;
        match header(buf) {
            Header::Empty | Header::Truncated | Header::Invalid => {
                return if at_start {
                    Member::Raised("ReadError")
                } else {
                    Member::Missing
                };
            }
            Header::End => return Member::Missing,
            Header::Unsupported => return Member::Unsupported,
            Header::Read { name, size, kind } => {
                let regular = matches!(kind, b'0' | 0 | b'7');
                let supported = regular || matches!(kind, b'1' | b'2' | b'5' | b'6' | b'3' | b'4');
                let data_offset = pos;
                offset = data_offset;
                if regular || !supported {
                    let blocks = size.div_ceil(512).saturating_mul(512);
                    match usize::try_from(blocks)
                        .ok()
                        .and_then(|b| offset.checked_add(b))
                    {
                        Some(next) => offset = next,
                        None => return Member::Unsupported,
                    }
                }
                if regular && name == path.as_bytes() {
                    return Member::Found {
                        offset: data_offset,
                        size,
                    };
                }
            }
        }
    }
}

/// `f.extractfile(member).read()` after `find`.
fn member_data(data: &[u8], offset: usize, size: u64) -> Result<Vec<u8>, Error> {
    let end = usize::try_from(size)
        .ok()
        .and_then(|s| offset.checked_add(s))
        .filter(|end| *end <= data.len())
        .ok_or_else(|| Error::raised("ReadError"))?;
    Ok(data[offset..end].to_vec())
}

/// What `measure` reads from a release artifact before running the browser.
#[derive(Debug, PartialEq, Eq)]
enum Extract {
    /// The member's text.
    Html(String),
    /// No regular file of that name, or one over 1 MiB: `unavailable_surface`.
    Unavailable,
    /// Python raises this exception.
    Raised(&'static str),
    /// An archive only Python's `tarfile` reads exactly here.
    Python,
}

fn text_of(bytes: Vec<u8>) -> Extract {
    match String::from_utf8(bytes) {
        Ok(html) => Extract::Html(html),
        Err(_) => Extract::Raised("UnicodeDecodeError"),
    }
}

/// `tarfile.open(fileobj=io.BytesIO(data))` (mode `r:*`), the first regular member named `path`,
/// and its text. Uncompressed archives with plain headers are read here; pax and GNU headers go
/// through `pylib::tarfile` where its outcome is unambiguous; anything else is Python's.
fn extract(data: &[u8], path: &str) -> Extract {
    let compressed: [&[u8]; 4] = [
        &[0x1f, 0x8b],
        b"BZh",
        &[0xfd, b'7', b'z', b'X', b'Z', 0],
        &[0x28, 0xb5, 0x2f, 0xfd],
    ];
    if compressed.iter().any(|m| data.starts_with(m))
        || (data.len() >= 4 && data[0] & 0xf0 == 0x50 && data[1..4] == [0x2a, 0x4d, 0x18])
    {
        return Extract::Python;
    }
    match find(data, path) {
        Member::Found { size, .. } if size > 1 << 20 => Extract::Unavailable,
        Member::Found { offset, size } => match member_data(data, offset, size) {
            Ok(bytes) => text_of(bytes),
            Err(_) => Extract::Raised("ReadError"),
        },
        Member::Missing => Extract::Unavailable,
        Member::Raised(name) => Extract::Raised(name),
        Member::Unsupported => extended(data, path),
    }
}

/// `extract` for archives with extension headers, through `pylib::tarfile`. Its `Fail::Tar` while
/// reading headers does not say whether Python raised `ReadError` or `ValueError`, so such an
/// archive stays Python's.
fn extended(data: &[u8], path: &str) -> Extract {
    let Ok(mut archive) = tarfile::Archive::open(data) else {
        return Extract::Python;
    };
    loop {
        match archive.next_member() {
            Ok(Some(m)) if m.name == path.as_bytes() && m.isfile() => {
                if m.size > 1 << 20 {
                    return Extract::Unavailable;
                }
                if m.issparse() {
                    return Extract::Python;
                }
                // A short member is the one way `read_data` fails: `ReadError`.
                return match archive.read_data(&m) {
                    Ok(bytes) => text_of(bytes),
                    Err(tarfile::Fail::Tar) => Extract::Raised("ReadError"),
                    Err(_) => Extract::Python,
                };
            }
            Ok(Some(_)) => {}
            Ok(None) => return Extract::Unavailable,
            Err(_) => return Extract::Python,
        }
    }
}

/// Whether Rust reads the artifact of `r` exactly as Python does (or fails as Python fails).
fn readable(c: &Store, r: &Value, path: &str) -> bool {
    let artifact = r.get("manifest").and_then(|m| m.get("artifact"));
    match artifact.and_then(Value::as_str).map(|h| c.read_artifact(h)) {
        Some(Ok(data)) => extract(&data, path) != Extract::Python,
        _ => true,
    }
}

/// A sampled row: `{"count": 1, "value": "..."}` in the driver's key order.
fn row_value(row: &J) -> Option<Value> {
    let J::Dict(pairs) = row else { return None };
    let mut out = Map::new();
    for (k, v) in pairs {
        let k = String::from_utf8(k.clone()).ok()?;
        let v = match v {
            J::Int(n) => json!(n.as_i64()?),
            J::Str(_) => json!(v.as_str()?),
            J::Null => Value::Null,
            _ => return None,
        };
        out.insert(k, v);
    }
    Some(Value::Object(out))
}

fn has_repeated_key(j: &J) -> bool {
    let mut stack = vec![j];
    while let Some(j) = stack.pop() {
        match j {
            J::List(items) => stack.extend(items.iter()),
            J::Dict(pairs) => {
                let mut seen = std::collections::HashSet::new();
                if !pairs.iter().all(|(k, _)| seen.insert(k)) {
                    return true;
                }
                stack.extend(pairs.iter().map(|(_, v)| v));
            }
            _ => {}
        }
    }
    false
}

fn is_int(j: &J, want: Option<i64>) -> bool {
    match j {
        J::Int(n) => want.is_none_or(|w| n.as_i64() == Some(w)),
        _ => false,
    }
}

/// `measure(c, r, binding)`: render the bound element of a release's artifact in both themes.
pub fn measure(c: &Store, r: &Value, binding: &Value) -> Result<Value, Error> {
    let manifest = item(r, "manifest")?;
    let data = c.read_artifact(text(item(manifest, "artifact")?)?)?;
    let path = text(item(binding, "path")?)?;
    let html = match extract(&data, path) {
        Extract::Python => {
            return Err(Error::new(
                FALLBACK,
                "an archive Python's tarfile must read",
            ));
        }
        Extract::Raised(name) => return Err(Error::raised(name)),
        Extract::Unavailable => return Err(Error::new("unavailable_surface", "")),
        Extract::Html(html) => html,
    };
    let probe = json!({
        "html": html,
        "selector": item(binding, "selector")?,
        "property": item(binding, "property")?,
    });
    let probe = py::dumps(&probe, &py::Dumps::default());
    let mut env = Vec::new();
    for k in ["HOME", "PATH", "TMPDIR", "PLAYWRIGHT_BROWSERS_PATH"] {
        match std::env::var(k) {
            Ok(v) => env.push((k.to_string(), v)),
            Err(std::env::VarError::NotPresent) => {}
            Err(std::env::VarError::NotUnicode(_)) => {
                return Err(Error::new(
                    FALLBACK,
                    "an environment value that is not UTF-8",
                ));
            }
        }
    }
    let package = c.root.join("node_modules/playwright");
    let package = package
        .to_str()
        .ok_or_else(|| Error::new(FALLBACK, "an installation path that is not UTF-8"))?;
    // A browser or Node warning is diagnostic output. Only a successful probe's stdout
    // can attest to a rendering. Never include page contents or raw stderr in an error.
    let mut diagnostics = Map::new();
    let args: Vec<String> = ["node", "-e", CHECK, package]
        .iter()
        .map(|s| s.to_string())
        .collect();
    let (code, res) = delivery_checks::cmd(
        &args,
        probe.as_bytes(),
        20.0,
        Some(env.as_slice()),
        false,
        Some(&mut diagnostics),
    )?;
    if code != 0 {
        // The driver emits one fixed label on failure. Never forward a partial label or extra output.
        if code == 1 && fixed_label(&res) {
            return Err(Error::new("executor_failed", res));
        }
        return Err(Error::new(
            "executor_failed",
            format!("Browser replay exited with status {code}"),
        ));
    }
    let invalid_json = || Error::new("invalid_sample", "Browser replay returned invalid JSON");
    let render = pyjson::loads(&res, pyjson::Options::default()).map_err(|_| invalid_json())?;
    // `object_pairs_hook=distinct` raises when an object closes with a repeated key.
    require(!has_repeated_key(&render), "invalid_sample", "")?;
    let J::Dict(pairs) = &render else {
        return Err(Error::new("invalid_sample", ""));
    };
    let keys: Vec<&[u8]> = pairs.iter().map(|(k, _)| k.as_slice()).collect();
    require(
        keys.len() == 2 && keys.contains(&&b"light"[..]) && keys.contains(&&b"dark"[..]),
        "invalid_sample",
        "",
    )?;
    for (_, row) in pairs {
        let ok = match row {
            J::Dict(fields) => {
                let names: Vec<&[u8]> = fields.iter().map(|(k, _)| k.as_slice()).collect();
                let count = row.get("count");
                let value = row.get("value");
                names.len() == 2
                    && names.contains(&&b"count"[..])
                    && names.contains(&&b"value"[..])
                    && count.is_some_and(|n| is_int(n, None) && matches!(n, J::Int(x) if !x.neg))
                    && if count.is_some_and(|n| is_int(n, Some(1))) {
                        matches!(value, Some(J::Str(_)))
                    } else {
                        matches!(value, Some(J::Null))
                    }
            }
            _ => false,
        };
        require(ok, "invalid_sample", "")?;
    }
    let available = pairs.iter().all(|(_, row)| {
        row.get("count").is_some_and(|n| is_int(n, Some(1)))
            && matches!(row.get("value"), Some(J::Str(s)) if !s.is_empty())
    });
    require(available, "unavailable_surface", "")?;
    let mut rendered = Map::new();
    for (k, row) in pairs {
        let k = String::from_utf8(k.clone()).unwrap_or_default();
        // A lone surrogate in a sampled style is the one value Rust cannot store as Python does.
        let row = row_value(row).ok_or_else(|| {
            Error::new("operation_failed", "a sampled style Rust cannot represent")
        })?;
        rendered.insert(k, row);
    }
    let mut out = json!({
        "binding": binding,
        "release": item(r, "id")?,
        "ticket": item(manifest, "ticket")?,
        "artifact": item(manifest, "artifact")?,
        "evidence": item(manifest, "evidence")?,
        "render": rendered,
    });
    if !diagnostics.is_empty() {
        out["stderr"] = Value::Object(diagnostics);
    }
    Ok(out)
}

/// `re.fullmatch(r"Browser replay (error|timeout|crash SIG[A-Z]{2,8}(?= at launch$)) at (launch|input|close|(?:light|dark)\.(?:context|content|selection|close))", res)`.
fn fixed_label(res: &str) -> bool {
    let Some(rest) = res.strip_prefix("Browser replay ") else {
        return false;
    };
    // A crash is named only at launch: `crash SIG` and 2 to 8 capitals, then " at launch".
    if let Some(signal) = rest
        .strip_prefix("crash SIG")
        .and_then(|s| s.strip_suffix(" at launch"))
    {
        return (2..=8).contains(&signal.len()) && signal.bytes().all(|b| b.is_ascii_uppercase());
    }
    let Some(stage) = rest
        .strip_prefix("error at ")
        .or_else(|| rest.strip_prefix("timeout at "))
    else {
        return false;
    };
    matches!(stage, "launch" | "input" | "close")
        || ["light.", "dark."].iter().any(|t| {
            stage
                .strip_prefix(t)
                .is_some_and(|s| matches!(s, "context" | "content" | "selection" | "close"))
        })
}

/// `_applies(rule, binding)`: the design driver checks the managed index, never arbitrary replay
/// paths.
fn applies(rule: &Value, binding: &Value) -> Result<bool, Error> {
    Ok(py::eq(item(binding, "path")?, &json!("app/index.html"))
        && py::eq(
            get(rule, "selector")?.unwrap_or(&Value::Null),
            item(binding, "selector")?,
        )
        && py::eq(
            get(rule, "property")?.unwrap_or(&Value::Null),
            item(binding, "property")?,
        ))
}

/// `_detector(...)`: explain a reproduced mismatch using the original release's browser
/// observations.
fn detector(
    proof: Option<&Value>,
    manifest: &Value,
    binding: &Value,
    theme: &Value,
    expected: &Value,
    rules: &Value,
) -> Result<Map<String, Value>, Error> {
    let mut data = Map::new();
    data.insert("theme".into(), theme.clone());
    data.insert("expected".into(), expected.clone());
    let result = |data: &Map<String, Value>, kind: &str, message: &str| {
        let mut detection = data.clone();
        detection.insert("kind".into(), json!(kind));
        let mut out = Map::new();
        out.insert("detector".into(), json!(message));
        out.insert("detection".into(), Value::Object(detection));
        out
    };
    let unknown = result(
        &data,
        "unconfirmed",
        "original design check unavailable or inconsistent",
    );
    let Some(proof) = proof.filter(|p| py::truthy(p)) else {
        return Ok(unknown);
    };
    if get(proof, "passed")? != Some(&Value::Bool(true)) {
        return Ok(unknown);
    }
    for k in ["run", "verifier", "evidence"] {
        let m = get(manifest, k)?;
        if !m.is_some_and(py::truthy)
            || !py::eq(get(proof, k)?.unwrap_or(&Value::Null), item(manifest, k)?)
        {
            return Ok(unknown);
        }
    }
    let source = get(proof, "manifest")?;
    let Some(source @ Value::Object(_)) = source else {
        return Ok(unknown);
    };
    for k in ["artifact", "ticket", "project", "candidate"] {
        let m = get(manifest, k)?;
        if !m.is_some_and(py::truthy)
            || !py::eq(get(source, k)?.unwrap_or(&Value::Null), item(manifest, k)?)
        {
            return Ok(unknown);
        }
    }
    // KeyError, TypeError and ValueError mean the original check is unavailable.
    let checks = (|| -> Result<Option<Value>, Error> {
        let screens = item(item(item(proof, "integrated")?, "ui")?, "evidence")?;
        let mut matching = Vec::new();
        for row in iterate(screens)? {
            if py::eq(item(&row, "colorScheme")?, theme) {
                matching.push(row);
            }
        }
        if matching.len() != 1 {
            return Err(Error::raised("ValueError"));
        }
        let checks = item(&matching[0], "themeChecks")?.clone();
        let theme = text(theme)?;
        let mut declared = Vec::new();
        for r in iterate(rules)? {
            declared.push(json!({
                "selector": item(&r, "selector")?,
                "property": item(&r, "property")?,
                "value": item(&r, theme)?,
            }));
        }
        Ok(py::eq(&checks, &Value::Array(declared)).then_some(checks))
    })();
    let checks = match checks {
        Ok(Some(checks)) => checks,
        Ok(None) => return Ok(unknown),
        Err(e)
            if matches!(
                e.exception.as_deref(),
                Some("KeyError" | "TypeError" | "ValueError")
            ) =>
        {
            return Ok(unknown);
        }
        Err(e) => return Err(e),
    };
    data.insert("run".into(), item(manifest, "run")?.clone());
    let mut values = Vec::new();
    for row in iterate(&checks)? {
        if applies(&row, binding)? {
            values.push(item(&row, "value")?.clone());
        }
    }
    if values.is_empty() {
        return Ok(result(
            &data,
            "missing_assertion",
            "acceptance absent from executable design assertions",
        ));
    }
    if values.len() != 1 || !values[0].is_string() {
        return Ok(unknown);
    }
    data.insert("checked".into(), values[0].clone());
    data.insert("declared".into(), values[0].clone());
    if !py::eq(&values[0], expected) {
        return Ok(result(
            &data,
            "conflicting_assertion",
            "checked design value differs from requested value",
        ));
    }
    Ok(result(
        &data,
        "replay_difference",
        "original browser check and artifact replay disagree",
    ))
}

/// `PurePosixPath(p)`: is it absolute, does a part equal "..", and is the suffix ".html"?
fn path_checks(p: &str) -> (bool, bool, bool) {
    let absolute = p.starts_with('/');
    let parts: Vec<&str> = p
        .split('/')
        .filter(|s| !s.is_empty() && *s != ".")
        .collect();
    let parent = parts.contains(&"..");
    let name = parts.last().copied().unwrap_or("");
    let html = name
        .strip_suffix(".html")
        .is_some_and(|stem| stem.bytes().any(|b| b != b'.'));
    (absolute, parent, html)
}

fn object(v: Value) -> Map<String, Value> {
    match v {
        Value::Object(m) => m,
        _ => Map::new(),
    }
}

fn followup(c: &Store, id: &str, data: Value) -> Result<Value, Error> {
    c.put("followup", id, &object(data), None)
}

/// `report(c, a)`: classify a reported design difference against the release history.
pub fn report(c: &mut Store, a: &Value) -> Result<Value, Error> {
    let pid = item(a, "project")?;
    let mut releases = Vec::new();
    for r in c.all("release")? {
        if py::eq(item(&r, "project")?, pid) && {
            let s = item(&r, "state")?;
            py::eq(s, &json!("retired")) || py::eq(s, &json!("active"))
        } {
            releases.push(r);
        }
    }
    let theme = item(a, "theme")?;
    let valid = (py::eq(theme, &json!("light")) || py::eq(theme, &json!("dark"))) && {
        let expected = item(a, "expected")?;
        expected
            .as_str()
            .is_some_and(|e| (1..=200).contains(&py::len(e)))
    };
    require(valid, "invalid_design", "")?;
    let project = c.need_value("project", pid)?;
    let policy = item(&project, "policy")?;
    let mut surfaces = dict_of(get_or(policy, "surfaces", &json!({}))?)?;
    if get(policy, "product")?.is_some_and(py::truthy) && !surfaces.contains_key("sign-in") {
        surfaces.insert(
            "sign-in".into(),
            json!({"path": "app/index.html", "selector": "button.sign-in",
                   "property": "background-color", "aliases": ["login", "sign in"]}),
        );
    }
    let mut choices = Vec::new();
    for (name, spec) in &surfaces {
        let wanted = item(a, "surface")?;
        let mut names = vec![json!(name)];
        names.extend(iterate(get_or(spec, "aliases", &json!([]))?)?);
        if names.iter().any(|n| py::eq(wanted, n)) {
            choices.push((name.clone(), spec.clone()));
        }
    }
    if choices.len() != 1 {
        let id = uid();
        let state = if choices.is_empty() {
            "unlinked"
        } else {
            "ambiguous"
        };
        return followup(
            c,
            &id,
            json!({"project": pid, "state": state, "surface": item(a, "surface")?}),
        );
    }
    let (surface, binding) = choices.remove(0);
    let path = match item(&binding, "path")? {
        Value::String(p) => p.clone(),
        _ => return Err(Error::raised("TypeError")),
    };
    let (absolute, parent, html) = path_checks(&path);
    let mut valid = !absolute && !parent && html;
    if valid {
        for k in ["selector", "property"] {
            let v = item(&binding, k)?;
            if !v.as_str().is_some_and(|s| (1..=256).contains(&py::len(s))) {
                valid = false;
                break;
            }
        }
    }
    require(valid, "invalid_design", "")?;
    let public = json!("public");
    require(
        py::eq(
            get_or(a, "audience", &public)?,
            get_or(&binding, "audience", &public)?,
        ),
        "wrong_audience",
        "",
    )?;
    let wanted_current = get(a, "current")?.filter(|v| py::truthy(v));
    let wanted_first = get(a, "first")?.filter(|v| py::truthy(v));
    let mut affected = Vec::new();
    for r in &releases {
        if wanted_current.is_none() || py::eq(item(r, "id")?, item(a, "current")?) {
            affected.push(r.clone());
        }
    }
    let mut initial = Vec::new();
    for r in &releases {
        if wanted_first.is_none() || py::eq(item(r, "id")?, item(a, "first")?) {
            initial.push(r.clone());
        }
    }
    if initial.is_empty() || affected.is_empty() {
        let id = uid();
        let missing = if initial.is_empty() {
            "original"
        } else {
            "affected"
        };
        return followup(
            c,
            &id,
            json!({"project": pid, "state": "history_unavailable", "surface": surface,
                   "missing": missing, "clarification": true}),
        );
    }
    let expected = item(a, "expected")?.clone();
    let theme_text = text(theme)?.to_string();
    let property = text(item(&binding, "property")?)?.to_string();
    // Only an explicit commitment may correct a historical success. A caller
    // can report what they expected but cannot create a past obligation.
    let commitment = |c: &Store, release: &Value| -> Result<bool, Error> {
        let ticket = c.need_value("ticket", item(item(release, "manifest")?, "ticket")?)?;
        let exact = format!(
            "Rendered {} {} {} {}",
            theme_text,
            surface,
            property,
            text(&expected)?
        );
        if contains(item(&ticket, "acceptance")?, &json!(exact))? {
            return Ok(true);
        }
        for spec in iterate(get_or(&ticket, "design", &json!([]))?)? {
            if applies(&spec, &binding)?
                && py::eq(get(&spec, &theme_text)?.unwrap_or(&Value::Null), &expected)
            {
                return Ok(true);
            }
        }
        Ok(false)
    };
    let current = if wanted_current.is_some() {
        affected.last().cloned()
    } else {
        let mut found = None;
        for r in &affected {
            if py::eq(item(r, "state")?, &json!("active")) {
                found = Some(r.clone());
                break;
            }
        }
        found.or_else(|| affected.last().cloned())
    }
    .expect("affected is not empty");
    // An older client cannot have received a later commitment. Follow the
    // actual deployment ancestry, not mutable release row order.
    let mut by_id: Map<String, Value> = Map::new();
    for r in &releases {
        let id = item(r, "id")?;
        let Value::String(id) = id else {
            return Err(Error::new(FALLBACK, "a release id that is not a string"));
        };
        by_id.insert(id.clone(), r.clone());
    }
    let mut ancestry: Vec<Value> = Vec::new();
    let mut cursor = Some(current.clone());
    while let Some(r) = cursor.as_ref().filter(|r| py::truthy(r)) {
        let id = item(r, "id")?.clone();
        if py::value::member(&ancestry, &id)? {
            break;
        }
        ancestry.push(id);
        let previous = get(item(r, "manifest")?, "previous")?;
        cursor = match previous {
            Some(Value::String(p)) => by_id.get(p).cloned(),
            Some(p @ (Value::Array(_) | Value::Object(_))) => {
                py::value::hashable(p)?;
                None
            }
            _ => None,
        };
    }
    if wanted_first.is_some() && !py::value::member(&ancestry, item(a, "first")?)? {
        let id = uid();
        return followup(
            c,
            &id,
            json!({"project": pid, "state": "unlinked", "surface": surface,
                   "reason": "unrelated_release"}),
        );
    }
    let mut candidates = Vec::new();
    for r in &initial {
        if py::value::member(&ancestry, item(r, "id")?)? && commitment(c, r)? {
            candidates.push(r.clone());
        }
    }
    let preference = json!("preference");
    if wanted_first.is_none()
        && candidates.len() > 1
        && !py::eq(get(a, "intent")?.unwrap_or(&Value::Null), &preference)
    {
        let id = uid();
        let ids: Vec<Value> = candidates
            .iter()
            .map(|r| item(r, "id").cloned())
            .collect::<Result<_, _>>()?;
        return followup(
            c,
            &id,
            json!({"project": pid, "state": "ambiguous", "surface": surface,
                   "candidates": ids, "clarification": true}),
        );
    }
    let first = match candidates.first() {
        Some(r) => r.clone(),
        None if wanted_first.is_some() => initial[0].clone(),
        None => current.clone(),
    };
    let intent = get_or(a, "intent", &json!("defect"))?.clone();
    let themes = if py::eq(&intent, &preference) {
        let fallback = get_or(policy, "themes", &json!([]))?.clone();
        get(a, "themes")?.cloned().unwrap_or(fallback)
    } else {
        json!([theme])
    };
    let valid = match &themes {
        Value::Array(items) => items
            .iter()
            .all(|v| py::eq(v, &json!("light")) || py::eq(v, &json!("dark"))),
        _ => false,
    };
    require(valid, "invalid_design", "")?;
    let target: Vec<Value> = ["light", "dark"]
        .iter()
        .filter(|v| py::contains(&themes, &json!(v)))
        .map(|v| json!(v))
        .collect();
    let key = digest(&json!([
        pid,
        item(&project, "rev")?,
        surface,
        binding,
        item(&first, "id")?,
        item(&current, "id")?,
        theme,
        expected,
        intent,
        target
    ]))
    .map_err(|_| Error::raised("ValueError"))?;
    if c.get("followup", &key)?.is_some_and(|f| py::truthy(&f)) {
        c.event(
            "duplicate_report",
            &key,
            &json!({"surface": item(a, "surface")?}),
        )?;
        return c.need("followup", &key);
    }
    // Python must read an archive this port does not, before the first browser run.
    for r in [&current, &first] {
        if !readable(c, r, &path) {
            return Err(Error::new(
                FALLBACK,
                "an archive Python's tarfile must read",
            ));
        }
    }
    let measured = (|| -> Result<(Value, Value), Error> {
        let actual = measure(c, &current, &binding)?;
        let original = if py::eq(&first, &current) {
            actual.clone()
        } else {
            measure(c, &first, &binding)?
        };
        Ok((actual, original))
    })();
    let (actual, original) = match measured {
        Ok(pair) => pair,
        Err(e)
            if e.exception.is_none()
                && matches!(e.code.as_str(), "missing_artifact" | "unavailable_surface") =>
        {
            return followup(
                c,
                &key,
                json!({"project": pid, "surface": surface, "state": "history_unavailable",
                       "reason": e.code, "first": item(&first, "id")?,
                       "affected": item(&current, "id")?, "clarification": true}),
            );
        }
        Err(e) => return Err(e),
    };
    let col = |r: &Value| -> Result<Value, Error> {
        Ok(item(item(item(r, "render")?, &theme_text)?, "value")?.clone())
    };
    let origin = c.need_value("ticket", item(&original, "ticket")?)?;
    let state = if py::eq(&intent, &preference) {
        "new_intent"
    } else if !commitment(c, &first)?
        && (!py::eq(&col(&original)?, &expected) || !py::eq(&col(&actual)?, &expected))
    {
        "unconfirmed_commitment"
    } else if !py::eq(&first, &current) && !py::eq(&col(&actual)?, &expected) && {
        let later = c.need_value("ticket", item(&actual, "ticket")?)?;
        let mut superseded = false;
        for rule in iterate(get_or(&later, "design", &json!([]))?)? {
            if applies(&rule, &binding)?
                && py::eq(
                    get(&rule, &theme_text)?.unwrap_or(&Value::Null),
                    &col(&actual)?,
                )
            {
                superseded = true;
                break;
            }
        }
        superseded
    } {
        "superseded_intent"
    } else if !py::eq(&col(&original)?, &expected) {
        if !py::eq(&col(&actual)?, &expected) {
            "incomplete"
        } else {
            "corrected"
        }
    } else if !py::eq(&col(&actual)?, &expected) {
        "regression"
    } else {
        "not_reproduced"
    };
    if matches!(state, "incomplete" | "corrected") {
        let manifest = item(&first, "manifest")?;
        let proof = match get(manifest, "run")? {
            Some(run) if py::truthy(run) => c.get_value("verification", item(manifest, "run")?)?,
            _ => None,
        };
        let declared = get_or(&origin, "design", &json!([]))?.clone();
        let mut data = object(json!({
            "project": pid,
            "report": key,
            "original": original,
            "failure": format!("rendered {property} differs from requested design"),
            "evidence": item(manifest, "evidence")?,
            "declared": declared,
        }));
        let explained = detector(
            proof.as_ref(),
            manifest,
            &binding,
            theme,
            &expected,
            &declared,
        )?;
        data.extend(explained);
        let id = match item(&origin, "id")? {
            Value::String(id) => id.clone(),
            _ => return Err(Error::new(FALLBACK, "a ticket id that is not a string")),
        };
        c.put("correction", &id, &data, None)?;
    }
    let mut conflict = Vec::new();
    for v in set(get_or(policy, "protected_themes", &json!([]))?)? {
        if target.iter().any(|t| py::eq(t, &v)) {
            conflict.push(v);
        }
    }
    let mut conflict: Vec<String> = conflict
        .into_iter()
        .filter_map(|v| v.as_str().map(str::to_string))
        .collect();
    conflict.sort();
    let clarification = state == "unconfirmed_commitment"
        || (state == "new_intent" && (target.is_empty() || !conflict.is_empty()));
    let mut follow = Value::Null;
    if matches!(state, "incomplete" | "regression" | "new_intent") && !clarification {
        let mut values = Vec::new();
        for theme in ["light", "dark"] {
            let value = if target.iter().any(|t| py::eq(t, &json!(theme))) {
                expected.clone()
            } else {
                item(item(item(&actual, "render")?, theme)?, "value")?.clone()
            };
            values.push((theme, value));
        }
        let index = path == "app/index.html";
        let design = if index {
            let mut d = Map::new();
            d.insert("selector".into(), item(&binding, "selector")?.clone());
            d.insert("property".into(), item(&binding, "property")?.clone());
            for (theme, value) in &values {
                d.insert(theme.to_string(), value.clone());
            }
            vec![Value::Object(d)]
        } else {
            vec![]
        };
        let label = |theme: &str, value: &Value| -> Result<String, Error> {
            Ok(format!(
                "Rendered {theme} {surface} {property} {}",
                text(value)?
            ))
        };
        let mut verification = Map::new();
        if index {
            for (theme, value) in &values {
                verification.insert(label(theme, value)?, json!(["browser"]));
            }
        }
        let mut acceptance = Vec::new();
        for (theme, value) in &values {
            acceptance.push(json!(label(theme, value)?));
        }
        let submit = json!({
            "project": pid,
            "scope": [path],
            "source": key,
            "design": design,
            "verification": verification,
            "title": format!("Apply {surface} design {}", text(&expected)?),
            "authorized": false,
            "acceptance": acceptance,
        });
        follow = crate::call(c, "ticket.submit", &submit)?;
    }
    let ticket = if py::truthy(&follow) {
        item(&follow, "id")?.clone()
    } else {
        follow
    };
    followup(
        c,
        &key,
        json!({
            "project": pid,
            "surface": surface,
            "audience": get_or(&binding, "audience", &public)?,
            "state": state,
            "theme": theme,
            "expected": expected,
            "original": original,
            "current": actual,
            "acceptance": item(&origin, "acceptance")?,
            "ticket": ticket,
            "clarification": clarification,
            "themes": target,
            "conflict": conflict,
        }),
    )
}

#[cfg(test)]
mod tests {
    //! The archive reader against outcomes recorded from Python 3.14's `tarfile` (the reading
    //! steps of `measure`), from vectors/economy_report_tar.py. Only compressed archives are left
    //! to Python.
    use super::*;

    #[test]
    fn archives_read_as_python_reads_them() {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/vectors/economy_report_tar.json"
        );
        let cases: Vec<Value> =
            serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
        assert!(cases.len() >= 20);
        let mut compared = 0;
        for case in &cases {
            let hex = case["tar"].as_str().unwrap();
            let data: Vec<u8> = (0..hex.len())
                .step_by(2)
                .map(|i| u8::from_str_radix(&hex[i..i + 2], 16).unwrap())
                .collect();
            let path = case["path"].as_str().unwrap();
            let got = match extract(&data, path) {
                Extract::Python => {
                    assert!(case["python_only"].as_bool().unwrap(), "{}", case["name"]);
                    continue;
                }
                Extract::Raised(name) => json!({"raised": name}),
                Extract::Unavailable => json!({"error": "unavailable_surface"}),
                Extract::Html(s) => json!({"ok": mw_core::sha256_hex(s.as_bytes())}),
            };
            assert!(!case["python_only"].as_bool().unwrap(), "{}", case["name"]);
            assert_eq!(got, case["expect"], "{}", case["name"]);
            compared += 1;
        }
        assert!(compared >= 20);
    }

    #[test]
    fn driver_is_python_s_check() {
        // sha256 of `economy_report.CHECK` in Python 3.14.
        assert_eq!(
            mw_core::sha256_hex(CHECK.as_bytes()),
            "17e9ca6c008f31a8b0291786ae9583196731a748eccfc35fc24f6461bbbdee0f"
        );
    }

    #[test]
    fn labels_match_the_driver_pattern() {
        assert!(fixed_label("Browser replay error at launch"));
        assert!(fixed_label("Browser replay timeout at dark.selection"));
        assert!(!fixed_label("Browser replay error at dark"));
        assert!(!fixed_label("Browser replay error at launch\n"));
        assert!(!fixed_label("Browser replay failed at launch"));
        assert!(fixed_label("Browser replay crash SIGSEGV at launch"));
        assert!(fixed_label("Browser replay crash SIGTRAP at launch"));
        assert!(!fixed_label("Browser replay crash SIGSEGV at input"));
        assert!(!fixed_label("Browser replay crash SIGA at launch"));
        assert!(!fixed_label("Browser replay crash SIGABCDEFGHI at launch"));
        assert!(!fixed_label("Browser replay crash SIGsegv at launch"));
        assert!(!fixed_label("Browser replay crash SIGSEGV at launch\n"));
    }

    #[test]
    fn paths_check_as_pure_posix_path() {
        for (p, want) in [
            ("app/index.html", (false, false, true)),
            ("a/.html", (false, false, false)),
            ("a/x..html", (false, false, true)),
            ("x.html/", (false, false, true)),
            ("//x.html", (true, false, true)),
            ("a/../b.html", (false, true, true)),
            ("a/./b.html", (false, false, true)),
            ("..html", (false, false, false)),
            ("", (false, false, false)),
        ] {
            assert_eq!(path_checks(p), want, "{p}");
        }
    }
}
