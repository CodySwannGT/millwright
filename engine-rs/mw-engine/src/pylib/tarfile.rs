//! The read path of Python's `tarfile` (CPython 3.14) over bytes in memory, as
//! `tarfile.open(fileobj=io.BytesIO(data), mode="r:")` iterates it: the same header checks, GNU
//! long names, old GNU sparse headers, pax extended and global headers, the same members, and the
//! same point where a damaged archive simply ends instead of failing.
//!
//! Names stay bytes: `tarfile` decodes them as UTF-8 with `surrogateescape`, which round-trips to
//! the same bytes for file system calls. Numbers are Python ints held in `i128`, saturated beyond
//! that range (where Python's exact values could only matter for sizes far beyond any limit).

use super::text::{digit, is_space};

const BLOCKSIZE: i128 = 512;

/// Why reading stopped: a `tarfile` exception, by the class the caller needs to tell apart.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Fail {
    /// `TarError` (`ReadError`...) or `ValueError` from inside `tarfile`.
    Tar,
    /// Another built-in exception that escapes `tarfile` unchanged (`IndexError`).
    Raised(&'static str),
    /// `RecursionError`: chained extension headers deeper than Python's stack allows.
    Recursion,
}

/// `HeaderError` subclasses, which `TarFile.next` handles by position, or a failure.
#[derive(Debug, Clone, PartialEq, Eq)]
enum E {
    Empty,
    Truncated,
    Eof,
    Invalid,
    Subsequent,
    Fail(Fail),
}

fn header(e: &E) -> bool {
    matches!(
        e,
        E::Empty | E::Truncated | E::Eof | E::Invalid | E::Subsequent
    )
}

/// One member, with the `TarInfo` fields the engine reads.
#[derive(Debug, Clone)]
pub struct Member {
    pub name: Vec<u8>,
    pub mode: i128,
    pub size: i128,
    pub kind: u8,
    pub sparse: bool,
    pub offset_data: i128,
    offset: i128,
    sparse_header: Option<(bool, i128)>,
}

const SUPPORTED: &[u8] = b"0\x001256734LKS";
const REGULAR: &[u8] = b"0\x007S";
const GNU: &[u8] = b"LKS";

impl Member {
    pub fn isreg(&self) -> bool {
        REGULAR.contains(&self.kind)
    }
    pub fn isfile(&self) -> bool {
        self.isreg()
    }
    pub fn isdir(&self) -> bool {
        self.kind == b'5'
    }
    pub fn issparse(&self) -> bool {
        self.sparse
    }
    fn supported(&self) -> bool {
        SUPPORTED.contains(&self.kind)
    }
}

fn rstrip_slash(mut name: Vec<u8>) -> Vec<u8> {
    while name.last() == Some(&b'/') {
        name.pop();
    }
    name
}

/// `nts`: up to the first NUL.
fn nts(s: &[u8]) -> Vec<u8> {
    match s.iter().position(|&b| b == 0) {
        Some(p) => s[..p].to_vec(),
        None => s.to_vec(),
    }
}

/// `int(text, base)` for a `str`: Unicode whitespace and decimal digits as Python reads them,
/// underscores between digits, an optional `0o` prefix in base 8. `None` for a ValueError.
pub fn int_str(text: &str, base: u32) -> Option<i128> {
    // `_PyUnicode_TransformDecimalAndSpaceToASCII`: characters below 127 stay as they are.
    let mut ascii = Vec::with_capacity(text.len());
    for ch in text.chars() {
        if (ch as u32) < 127 {
            ascii.push(ch as u8);
        } else if is_space(ch) {
            ascii.push(b' ');
        } else if let Some(d) = digit(ch) {
            ascii.push(b'0' + d as u8);
        } else {
            return None;
        }
    }
    int_ascii(&ascii, base, b" \t\n\x0b\x0c\r")
}

/// `int(data)` for `bytes`: ASCII only, whitespace as `Py_ISSPACE`.
pub fn int_bytes(data: &[u8]) -> Option<i128> {
    if data.contains(&0) {
        return None;
    }
    int_ascii(data, 10, b" \t\n\x0b\x0c\r")
}

/// CPython's `PyLong_FromString` for bases 8 and 10.
fn int_ascii(s: &[u8], base: u32, space: &[u8]) -> Option<i128> {
    let mut i = 0;
    while i < s.len() && space.contains(&s[i]) {
        i += 1;
    }
    let mut negative = false;
    if i < s.len() && (s[i] == b'+' || s[i] == b'-') {
        negative = s[i] == b'-';
        i += 1;
    }
    let mut after_prefix = false;
    if base == 8 && i + 1 < s.len() && s[i] == b'0' && (s[i + 1] == b'o' || s[i + 1] == b'O') {
        i += 2;
        after_prefix = true;
    }
    let mut value: i128 = 0;
    let mut digits = 0usize;
    let mut last_underscore = false;
    let mut saturated = false;
    while i < s.len() {
        let b = s[i];
        if b == b'_' {
            if last_underscore || (digits == 0 && !after_prefix) {
                return None;
            }
            last_underscore = true;
            i += 1;
            continue;
        }
        let d = match b {
            b'0'..=b'9' => u32::from(b - b'0'),
            _ => break,
        };
        if d >= base {
            return None;
        }
        last_underscore = false;
        digits += 1;
        match value
            .checked_mul(i128::from(base))
            .and_then(|v| v.checked_add(i128::from(d)))
        {
            Some(v) if !saturated => value = v,
            _ => saturated = true,
        }
        i += 1;
    }
    if digits == 0 || last_underscore {
        return None;
    }
    while i < s.len() && space.contains(&s[i]) {
        i += 1;
    }
    if i != s.len() {
        return None;
    }
    // sys.int_info.default_max_str_digits for bases that are not powers of two.
    if base == 10 && digits > 4300 {
        return None;
    }
    if saturated {
        value = i128::MAX;
    }
    Some(if negative { -value } else { value })
}

/// `nti`: a number field, octal text or GNU base-256.
fn nti(s: &[u8]) -> Result<i128, E> {
    let Some(&first) = s.first() else {
        return Err(E::Fail(Fail::Raised("IndexError")));
    };
    if first == 0o200 || first == 0o377 {
        let mut n: i128 = 0;
        for &b in &s[1..] {
            n = n.saturating_mul(256).saturating_add(i128::from(b));
        }
        if first == 0o377 {
            let span = 1i128.checked_shl(8 * (s.len() as u32 - 1)).unwrap_or(i128::MAX);
            n = -(span.saturating_sub(n));
        }
        return Ok(n);
    }
    let text = nts(s);
    if !text.is_ascii() {
        return Err(E::Invalid);
    }
    let text = String::from_utf8_lossy(&text).into_owned();
    let stripped = super::text::strip(&text);
    int_str(if stripped.is_empty() { "0" } else { stripped }, 8).ok_or(E::Invalid)
}

fn calc_chksums(buf: &[u8]) -> (i128, i128) {
    let bytes = buf[..148].iter().chain(&buf[156..512]);
    let unsigned: i128 = 256 + bytes.clone().map(|&b| i128::from(b)).sum::<i128>();
    let signed: i128 = 256 + bytes.map(|&b| i128::from(b as i8)).sum::<i128>();
    (unsigned, signed)
}

fn block(count: i128) -> Result<i128, E> {
    if count < 0 {
        return Err(E::Invalid);
    }
    let blocks = count / BLOCKSIZE + i128::from(count % BLOCKSIZE != 0);
    Ok(blocks.saturating_mul(BLOCKSIZE))
}

/// `TarFile` in read mode over an in-memory `BytesIO`.
pub struct Archive<'a> {
    data: &'a [u8],
    pos: i128,
    offset: i128,
    pax: Vec<(Vec<u8>, Vec<u8>)>,
    first: Option<Member>,
    loaded: bool,
    depth: usize,
}

/// How deep Python's stack lets chained GNU long-name and pax headers go (three frames each,
/// under the default limit of 1000), measured with `receive` called from a shallow stack.
pub const MAX_CHAIN: usize = 330;

fn set(map: &mut Vec<(Vec<u8>, Vec<u8>)>, key: Vec<u8>, value: Vec<u8>) {
    match map.iter_mut().find(|(k, _)| *k == key) {
        Some(slot) => slot.1 = value,
        None => map.push((key, value)),
    }
}

fn lookup<'m>(map: &'m [(Vec<u8>, Vec<u8>)], key: &[u8]) -> Option<&'m [u8]> {
    map.iter()
        .find(|(k, _)| k == key)
        .map(|(_, v)| v.as_slice())
}

/// `int(value)` for a pax value already decoded from UTF-8 (undecodable bytes never parse).
fn int_value(value: &[u8]) -> Option<i128> {
    std::str::from_utf8(value).ok().and_then(|s| int_str(s, 10))
}

impl<'a> Archive<'a> {
    /// `tarfile.open(fileobj=io.BytesIO(data), mode="r:")`, which reads the first member.
    pub fn open(data: &'a [u8]) -> Result<Archive<'a>, Fail> {
        let mut archive = Archive {
            data,
            pos: 0,
            offset: 0,
            pax: Vec::new(),
            first: None,
            loaded: false,
            depth: 0,
        };
        archive.first = archive.read_next()?;
        if archive.first.is_none() {
            archive.loaded = true;
        }
        Ok(archive)
    }

    /// The next member, as iterating the `TarFile` yields it.
    pub fn next_member(&mut self) -> Result<Option<Member>, Fail> {
        if let Some(first) = self.first.take() {
            return Ok(Some(first));
        }
        if self.loaded {
            return Ok(None);
        }
        let next = self.read_next()?;
        if next.is_none() {
            self.loaded = true;
        }
        Ok(next)
    }

    /// `ExFileObject.read()` for a regular, non-sparse member.
    pub fn read_data(&mut self, m: &Member) -> Result<Vec<u8>, Fail> {
        if m.size <= 0 {
            return Ok(Vec::new());
        }
        self.pos = m.offset_data;
        let got = self.read(m.size);
        if (got.len() as i128) != m.size {
            return Err(Fail::Tar);
        }
        Ok(got)
    }

    fn read(&mut self, n: i128) -> Vec<u8> {
        let len = self.data.len() as i128;
        if self.pos >= len || n <= 0 {
            return Vec::new();
        }
        let end = self.pos.saturating_add(n).min(len);
        let out = self.data[self.pos as usize..end as usize].to_vec();
        self.pos = end;
        out
    }

    /// `TarFile.next`.
    fn read_next(&mut self) -> Result<Option<Member>, Fail> {
        if self.offset != self.pos {
            if self.offset == 0 {
                return Ok(None);
            }
            self.pos = self.offset - 1;
            if self.read(1).is_empty() {
                return Err(Fail::Tar);
            }
        }
        self.depth = 0;
        match self.fromtarfile() {
            Ok(m) => Ok(Some(m)),
            Err(E::Eof) => Ok(None),
            Err(E::Invalid | E::Empty | E::Truncated) if self.offset == 0 => Err(Fail::Tar),
            Err(E::Invalid | E::Empty | E::Truncated) => Ok(None),
            Err(E::Subsequent) => Err(Fail::Tar),
            Err(E::Fail(f)) => Err(f),
        }
    }

    fn fromtarfile(&mut self) -> Result<Member, E> {
        self.depth += 1;
        if self.depth > MAX_CHAIN {
            return Err(E::Fail(Fail::Recursion));
        }
        let buf = self.read(BLOCKSIZE);
        let mut m = frombuf(&buf)?;
        m.offset = self.pos - BLOCKSIZE;
        self.proc_member(m)
    }

    fn proc_member(&mut self, m: Member) -> Result<Member, E> {
        match m.kind {
            b'L' | b'K' => self.proc_gnulong(m),
            b'S' => self.proc_sparse(m),
            b'x' | b'g' | b'X' => self.proc_pax(m),
            _ => self.proc_builtin(m),
        }
    }

    fn proc_builtin(&mut self, mut m: Member) -> Result<Member, E> {
        m.offset_data = self.pos;
        let mut offset = m.offset_data;
        if m.isreg() || !m.supported() {
            offset = offset.saturating_add(block(m.size)?);
        }
        self.offset = offset;
        let global = self.pax.clone();
        apply_pax_info(&mut m, &global)?;
        if m.isdir() {
            m.name = rstrip_slash(m.name);
        }
        Ok(m)
    }

    fn subsequent(&mut self) -> Result<Member, E> {
        match self.fromtarfile() {
            Err(e) if header(&e) => Err(E::Subsequent),
            other => other,
        }
    }

    fn proc_gnulong(&mut self, m: Member) -> Result<Member, E> {
        let buf = self.read(block(m.size)?);
        let mut next = self.subsequent()?;
        next.offset = m.offset;
        if m.kind == b'L' {
            next.name = nts(&buf);
        }
        if next.isdir() && next.name.last() == Some(&b'/') {
            next.name.pop();
        }
        Ok(next)
    }

    fn proc_sparse(&mut self, mut m: Member) -> Result<Member, E> {
        let (mut extended, origsize) = m.sparse_header.take().unwrap_or((false, 0));
        while extended {
            let buf = self.read(BLOCKSIZE);
            let mut pos = 0usize;
            for _ in 0..21 {
                let field = |a: usize, b: usize| &buf[a.min(buf.len())..b.min(buf.len())];
                nti(field(pos, pos + 12))?;
                nti(field(pos + 12, pos + 24))?;
                pos += 24;
            }
            extended = *buf
                .get(504)
                .ok_or(E::Fail(Fail::Raised("IndexError")))?
                != 0;
        }
        m.sparse = true;
        m.offset_data = self.pos;
        self.offset = m.offset_data.saturating_add(block(m.size)?);
        m.size = origsize;
        Ok(m)
    }

    fn proc_pax(&mut self, m: Member) -> Result<Member, E> {
        let buf = self.read(block(m.size)?);
        let global = m.kind == b'g';
        let mut headers = self.pax.clone();
        let mut raw: Vec<(Vec<u8>, Vec<u8>)> = Vec::new();
        let mut pos = 0usize;
        while buf.len() > pos && buf[pos] != 0 {
            // `re.match(rb"([0-9]{1,20}) ", buf, pos)`
            let digits = buf[pos..]
                .iter()
                .take(20)
                .take_while(|b| b.is_ascii_digit())
                .count();
            if digits == 0 || buf.get(pos + digits) != Some(&b' ') {
                return Err(E::Invalid);
            }
            let length: i128 = std::str::from_utf8(&buf[pos..pos + digits])
                .ok()
                .and_then(|s| s.parse().ok())
                .unwrap_or(i128::MAX);
            if length < 5 || (pos as i128).saturating_add(length) > buf.len() as i128 {
                return Err(E::Invalid);
            }
            let end = pos + length as usize - 1;
            let start = pos + digits + 1;
            let kv: &[u8] = if start < end { &buf[start..end] } else { &[] };
            let Some(eq) = kv.iter().position(|&b| b == b'=') else {
                return Err(E::Invalid);
            };
            if eq == 0 || buf[end] != 0x0a {
                return Err(E::Invalid);
            }
            raw.push((kv[..eq].to_vec(), kv[eq + 1..].to_vec()));
            pos += length as usize;
        }
        for (k, v) in &raw {
            set(&mut headers, k.clone(), v.clone());
        }
        if global {
            self.pax = headers.clone();
        }
        let mut next = self.subsequent()?;
        if lookup(&headers, b"GNU.sparse.map").is_some() {
            let map = lookup(&headers, b"GNU.sparse.map").unwrap_or_default();
            for x in map.split(|&b| b == b',') {
                int_value(x).ok_or(E::Fail(Fail::Tar))?;
            }
            next.sparse = true;
        } else if lookup(&headers, b"GNU.sparse.size").is_some() {
            for (k, v) in &raw {
                if k == b"GNU.sparse.offset" || k == b"GNU.sparse.numbytes" {
                    int_value(v).ok_or(E::Invalid)?;
                }
            }
            next.sparse = true;
        } else if lookup(&headers, b"GNU.sparse.major") == Some(b"1")
            && lookup(&headers, b"GNU.sparse.minor") == Some(b"0")
        {
            self.proc_gnusparse_10(&mut next)?;
        }
        if m.kind == b'x' || m.kind == b'X' {
            apply_pax_info(&mut next, &headers)?;
            next.offset = m.offset;
            if lookup(&headers, b"size").is_some() {
                let mut offset = next.offset_data;
                if next.isreg() || !next.supported() {
                    offset = offset.saturating_add(block(next.size)?);
                }
                self.offset = offset;
            }
        }
        Ok(next)
    }

    fn proc_gnusparse_10(&mut self, next: &mut Member) -> Result<(), E> {
        let value = |b: &[u8]| int_bytes(b).ok_or(E::Fail(Fail::Tar));
        let mut buf = self.read(BLOCKSIZE);
        let split = |buf: &[u8]| -> Result<(Vec<u8>, Vec<u8>), E> {
            let at = buf
                .iter()
                .position(|&b| b == b'\n')
                .ok_or(E::Fail(Fail::Tar))?;
            Ok((buf[..at].to_vec(), buf[at + 1..].to_vec()))
        };
        let (fields, rest) = split(&buf)?;
        buf = rest;
        let fields = value(&fields)?;
        let mut count: i128 = 0;
        while count < fields.saturating_mul(2) {
            if !buf.contains(&b'\n') {
                let more = self.read(BLOCKSIZE);
                buf.extend(more);
            }
            let (number, rest) = split(&buf)?;
            buf = rest;
            value(&number)?;
            count += 1;
        }
        next.offset_data = self.pos;
        next.sparse = true;
        Ok(())
    }
}

/// `TarInfo._apply_pax_info` for the fields the engine reads (name and size).
fn apply_pax_info(m: &mut Member, headers: &[(Vec<u8>, Vec<u8>)]) -> Result<(), E> {
    for (k, v) in headers {
        match k.as_slice() {
            b"GNU.sparse.name" => m.name = v.clone(),
            b"GNU.sparse.size" | b"GNU.sparse.realsize" => {
                m.size = int_value(v).ok_or(E::Fail(Fail::Tar))?;
            }
            b"size" => m.size = int_value(v).unwrap_or(0),
            b"path" => m.name = rstrip_slash(v.clone()),
            _ => {}
        }
    }
    Ok(())
}

/// `TarInfo.frombuf`.
fn frombuf(buf: &[u8]) -> Result<Member, E> {
    if buf.is_empty() {
        return Err(E::Empty);
    }
    if buf.len() as i128 != BLOCKSIZE {
        return Err(E::Truncated);
    }
    if buf.iter().all(|&b| b == 0) {
        return Err(E::Eof);
    }
    let chksum = nti(&buf[148..156])?;
    let (unsigned, signed) = calc_chksums(buf);
    if chksum != unsigned && chksum != signed {
        return Err(E::Invalid);
    }
    let mut name = nts(&buf[0..100]);
    let mode = nti(&buf[100..108])?;
    nti(&buf[108..116])?;
    nti(&buf[116..124])?;
    let size = nti(&buf[124..136])?;
    nti(&buf[136..148])?;
    let mut kind = buf[156];
    nti(&buf[329..337])?;
    nti(&buf[337..345])?;
    let prefix = nts(&buf[345..500]);
    if kind == 0 && name.last() == Some(&b'/') {
        kind = b'5';
    }
    let mut sparse_header = None;
    if kind == b'S' {
        let mut pos = 386;
        for _ in 0..4 {
            nti(&buf[pos..pos + 12])?;
            nti(&buf[pos + 12..pos + 24])?;
            pos += 24;
        }
        let extended = buf[482] != 0;
        let origsize = nti(&buf[483..495])?;
        sparse_header = Some((extended, origsize));
    }
    if kind == b'5' {
        name = rstrip_slash(name);
    }
    if !prefix.is_empty() && !GNU.contains(&kind) {
        let mut joined = prefix;
        joined.push(b'/');
        joined.extend(name);
        name = joined;
    }
    Ok(Member {
        name,
        mode,
        size,
        kind,
        sparse: false,
        offset_data: 0,
        offset: 0,
        sparse_header,
    })
}

/// `PurePosixPath(name).parts` for a name kept as bytes.
pub fn parts(name: &[u8]) -> Vec<&[u8]> {
    let mut out: Vec<&[u8]> = Vec::new();
    if name.is_empty() {
        return out;
    }
    let rel = if name[0] != b'/' {
        name
    } else if name.get(1) != Some(&b'/') || name.get(2) == Some(&b'/') {
        out.push(b"/");
        &name[1..]
    } else {
        out.push(b"//");
        &name[2..]
    };
    out.extend(
        rel.split(|&b| b == b'/')
            .filter(|x| !x.is_empty() && *x != b"."),
    );
    out
}

#[cfg(test)]
mod tests {
    //! Vectors recorded from CPython 3.14's `tarfile` by vectors/gen_worker_io.py: archives made
    //! with `tarfile` in ustar, GNU and pax formats, crafted extension headers, and damaged copies.
    use super::*;
    use serde_json::{Value, json};

    fn unbase64(s: &str) -> Vec<u8> {
        let mut out = Vec::new();
        let (mut acc, mut bits) = (0u32, 0);
        for b in s.bytes() {
            let v = match b {
                b'A'..=b'Z' => b - b'A',
                b'a'..=b'z' => b - b'a' + 26,
                b'0'..=b'9' => b - b'0' + 52,
                b'+' => 62,
                b'/' => 63,
                _ => continue,
            };
            acc = (acc << 6) | u32::from(v);
            bits += 6;
            if bits >= 8 {
                bits -= 8;
                out.push((acc >> bits) as u8);
            }
        }
        out
    }

    pub fn unpack(s: &str) -> Vec<u8> {
        miniz_oxide::inflate::decompress_to_vec_zlib(&unbase64(s)).unwrap()
    }

    fn hex(b: &[u8]) -> String {
        b.iter().map(|x| format!("{x:02x}")).collect()
    }

    fn fail(f: Fail) -> Value {
        match f {
            Fail::Tar => json!({"error": "tar"}),
            Fail::Recursion => json!({"error": "recursion"}),
            Fail::Raised(name) => json!({"raised": name}),
        }
    }

    /// The generator's `walk`: every member, reading the data of small regular files.
    fn walk(data: &[u8]) -> Value {
        let mut a = match Archive::open(data) {
            Ok(a) => a,
            Err(f) => return fail(f),
        };
        let mut out = Vec::new();
        loop {
            let m = match a.next_member() {
                Ok(Some(m)) => m,
                Ok(None) => break,
                Err(f) => return fail(f),
            };
            let mut rec = vec![
                json!(hex(&m.name)),
                json!(m.size.to_string()),
                json!(hex(&[m.kind])),
                json!(m.mode.to_string()),
                json!(m.issparse()),
                json!(m.isfile()),
                json!(m.isdir()),
            ];
            if m.isfile() && !m.issparse() && (0..1 << 20).contains(&m.size) {
                match a.read_data(&m) {
                    Ok(d) => rec.push(json!(mw_core::sha256_hex(&d))),
                    Err(Fail::Tar) => rec.push(json!("readerror")),
                    Err(f) => return fail(f),
                }
            }
            out.push(Value::Array(rec));
            if out.len() > 400 {
                break;
            }
        }
        json!({"ok": out})
    }

    #[test]
    fn archives_read_as_python_reads_them() {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/vectors/tarfile.json");
        let cases: Vec<Value> =
            serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
        assert!(cases.len() > 400);
        for (n, case) in cases.iter().enumerate() {
            let data = unpack(case["tar"].as_str().unwrap());
            assert_eq!(walk(&data), case["expect"], "archive {n}");
        }
    }

    #[test]
    fn ints_parse_as_python() {
        let path = concat!(env!("CARGO_MANIFEST_DIR"), "/vectors/worker_io.json");
        let v: Value = serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap();
        for case in v["ints"].as_array().unwrap() {
            let got = match case.get("s") {
                Some(s) => int_str(s.as_str().unwrap(), case["base"].as_u64().unwrap() as u32),
                None => {
                    let h = case["bytes"].as_str().unwrap();
                    let b: Vec<u8> = (0..h.len())
                        .step_by(2)
                        .map(|i| u8::from_str_radix(&h[i..i + 2], 16).unwrap())
                        .collect();
                    int_bytes(&b)
                }
            };
            let got = match got {
                None => Value::Null,
                Some(i) if i >= 1 << 126 => json!("big"),
                Some(i) if i <= -(1 << 126) => json!("-big"),
                Some(i) => json!(i),
            };
            assert_eq!(got, case["expect"], "{case}");
        }
    }

    #[test]
    fn parts_match_pure_posix_path() {
        let cases: &[(&[u8], &[&[u8]])] = &[
            (b"", &[]),
            (b"a/b", &[b"a", b"b"]),
            (b"/a", &[b"/", b"a"]),
            (b"//a", &[b"//", b"a"]),
            (b"///a", &[b"/", b"a"]),
            (b"a/./b/", &[b"a", b"b"]),
            (b"./a/../b", &[b"a", b"..", b"b"]),
            (b".", &[]),
            (b"//", &[b"//"]),
        ];
        for (name, want) in cases {
            assert_eq!(parts(name), want.to_vec(), "{name:?}");
        }
    }
}
