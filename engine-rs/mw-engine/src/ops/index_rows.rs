//! `engine/index_rows.py`: portable source indexes. Each packed revision can be read independently.
//! Helper only. Dependency: `miniz_oxide` inflates the zlib streams Python's `zlib` writes.

use crate::py::json::{Loads, loads};
use crate::py::value::getitem;
use mw_core::{digest, sha256_hex};
use mw_store::{Error, FALLBACK, Store, read_artifact, require, stored};
use serde_json::{Value, json};
use std::collections::HashSet;
use std::path::Path;

pub const MAX_BYTES: i64 = 64 * 1024 * 1024;
pub const CODEC: &str = "zlib-json-v1";

/// `key in record`: dict keys, list items or a substring; TypeError for anything else.
fn has(record: &Value, key: &str) -> Result<bool, Error> {
    match record {
        Value::Object(_) | Value::Array(_) | Value::String(_) => {
            Ok(crate::py::contains(record, &json!(key)))
        }
        _ => Err(Error::raised("TypeError")),
    }
}

fn invalid() -> Error {
    Error::new("invalid_index", "")
}

/// `zlib.decompressobj().decompress(data, limit)` followed by Python's checks: the whole input is
/// one complete zlib stream (window up to 32 KiB, no preset dictionary, valid Adler-32) whose
/// output fits in `limit` bytes. `None` where Python sees an error, a truncated stream or extra
/// input.
fn inflate(data: &[u8], limit: usize) -> Option<Vec<u8>> {
    use miniz_oxide::inflate::TINFLStatus;
    use miniz_oxide::inflate::core::{DecompressorOxide, decompress, inflate_flags};
    let (cmf, flg) = (*data.first()?, *data.get(1)?);
    if cmf & 0x0f != 8
        || cmf >> 4 > 7
        || flg & 0x20 != 0
        || (u16::from(cmf) * 256 + u16::from(flg)) % 31 != 0
    {
        return None;
    }
    let mut out = vec![0u8; limit];
    let mut state = Box::<DecompressorOxide>::default();
    let flags = inflate_flags::TINFL_FLAG_PARSE_ZLIB_HEADER
        | inflate_flags::TINFL_FLAG_COMPUTE_ADLER32
        | inflate_flags::TINFL_FLAG_USING_NON_WRAPPING_OUTPUT_BUF;
    let (status, consumed, written) = decompress(&mut state, data, &mut out, 0, flags);
    if status != TINFLStatus::Done || consumed != data.len() {
        return None;
    }
    out.truncate(written);
    Some(out)
}

/// `unpack(record, stored)`: the checked bytes of a packed revision.
pub fn unpack(record: &Value, data: &[u8]) -> Result<Vec<u8>, Error> {
    let spec = getitem(record, "row_encoding")?;
    let compatible = match spec {
        Value::Object(m) => {
            m.len() == 3
                && ["codec", "bytes", "sha256"]
                    .iter()
                    .all(|k| m.contains_key(*k))
                && m["codec"] == json!(CODEC)
        }
        _ => false,
    };
    require(compatible, "INCOMPATIBLE", "")?;
    let size = &spec["bytes"];
    let size = match size.as_i64() {
        Some(n) if !size.is_f64() => n,
        _ => return Err(invalid()),
    };
    let n = data.len() as i64;
    require(0 < n && n < size && size <= MAX_BYTES, "invalid_index", "")?;
    let out = inflate(data, size as usize + 1).ok_or_else(invalid)?;
    let ok = out.len() as i64 == size && spec["sha256"] == json!(sha256_hex(&out));
    require(ok, "invalid_index", "")?;
    Ok(out)
}

/// `decode(record, stored)`: the rows of a stored revision, packed or plain JSON.
pub fn decode(record: &Value, data: &[u8]) -> Result<Value, Error> {
    if !has(record, "row_encoding")? {
        return loads(data).map_err(|e| match e {
            Loads::Invalid(name) => Error::raised(name),
            Loads::Unrepresentable => Error::new(FALLBACK, "index outside Rust's exact range"),
        });
    }
    let rows = match loads(&unpack(record, data)?) {
        Ok(v) => v,
        Err(Loads::Invalid(_)) => return Err(invalid()),
        Err(Loads::Unrepresentable) => {
            return Err(Error::new(FALLBACK, "index outside Rust's exact range"));
        }
    };
    let Value::Object(r) = record else {
        return Err(Error::raised("AttributeError"));
    };
    let count = r.get("rows");
    let counted = count.is_some_and(|n| n.is_i64() || n.is_u64());
    let ok = match &rows {
        Value::Array(a) => counted && json!(a.len()) == *count.unwrap_or(&Value::Null),
        _ => false,
    };
    require(ok, "invalid_index", "")?;
    let sources = r.get("sources");
    require(sources.is_some_and(Value::is_object), "invalid_index", "")?;
    let sources = &sources.unwrap_or(&Value::Null);
    for row in rows.as_array().into_iter().flatten() {
        let ok = row.is_object()
            && ["repo", "revision", "path", "kind", "text"]
                .iter()
                .all(|k| row.get(*k).is_some_and(Value::is_string))
            && row.get("line").is_some_and(|l| l.is_i64() || l.is_u64())
            && row["line"].as_i64().is_none_or(|l| l >= 0)
            && Some(&row["revision"]) == sources.get(row["repo"].as_str().unwrap_or_default());
        require(ok, "invalid_index", "")?;
    }
    Ok(rows)
}

fn schema_version(c: &Store) -> Result<i64, Error> {
    c.db()
        .query_row("pragma user_version", (), |r| r.get(0))
        .map_err(|e| Error::new("storage", e.to_string()))
}

fn blob(record: &Value) -> Result<String, Error> {
    match getitem(record, "blob")? {
        Value::String(s) => Ok(s.clone()),
        // re.fullmatch on a non-string raises TypeError.
        _ => Err(Error::raised("TypeError")),
    }
}

/// `read(c, record)`.
pub fn read(c: &Store, record: &Value) -> Result<Value, Error> {
    if has(record, "row_encoding")? {
        require(schema_version(c)? >= 4, "INCOMPATIBLE", "")?;
    }
    let data = c.read_artifact(&blob(record)?)?;
    decode(record, &data)
}

/// `check_restore(c, directory, version)`: validate the incoming index before moving files or
/// transferring the writer.
pub fn check_restore(c: &Store, directory: &Path, version: i64) -> Result<(), Error> {
    let mut verified: HashSet<String> = HashSet::new();
    let mut check = |record: &Value, current: bool| -> Result<(), Error> {
        if !has(record, "row_encoding")? {
            return Ok(());
        }
        require(version >= 4, "INCOMPATIBLE", "")?;
        let key = digest(&json!([
            getitem(record, "blob")?,
            getitem(record, "row_encoding")?
        ]))
        .map_err(|_| Error::raised("ValueError"))?;
        if current {
            decode(record, &read_artifact(directory, &blob(record)?)?)?;
        } else if !verified.contains(&key) {
            // A retired revision still owns its artifact. Check its canonical bytes once.
            unpack(record, &read_artifact(directory, &blob(record)?)?)?;
        }
        verified.insert(key);
        Ok(())
    };
    for record in c.all("index")? {
        check(&record, true)?;
    }
    if version >= 4 {
        let bodies: Vec<String> = {
            let mut stmt = c
                .db()
                .prepare("select data from events where kind='index'")
                .map_err(|e| Error::new("storage", e.to_string()))?;
            let rows = stmt
                .query_map((), |r| r.get::<_, String>(0))
                .map_err(|e| Error::new("storage", e.to_string()))?;
            rows.collect::<Result<_, _>>()
                .map_err(|e| Error::new("storage", e.to_string()))?
        };
        for data in bodies {
            let event = stored(&data)?;
            check(getitem(&event, "body")?, false)?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{case_store, check, unhex, vectors};

    #[test]
    fn matches_python_vectors() {
        for case in vectors("index_rows") {
            let (home, store) = case_store(&case);
            let a = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "unpack" => unpack(&a[0], &unhex(a[1].as_str().unwrap()))
                    .map(|b| json!(String::from_utf8_lossy(&b))),
                "decode" => decode(&a[0], &unhex(a[1].as_str().unwrap())),
                "read" => read(&store, &a[0]),
                _ => check_restore(&store, &home.0, a[0].as_i64().unwrap()).map(|()| Value::Null),
            };
            check(&case, got);
        }
    }
}
