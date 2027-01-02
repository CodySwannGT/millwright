//! Subscripts, membership and file errors with Python's exceptions.

use super::eq;
use mw_store::Error;
use serde_json::Value;

/// `v[key]` for a string key: KeyError for a dict without it, TypeError for anything but a dict.
pub fn getitem<'a>(v: &'a Value, key: &str) -> Result<&'a Value, Error> {
    match v {
        Value::Object(m) => m.get(key).ok_or_else(|| Error::raised("KeyError")),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `d[key]` for a dict and any key value. Dict keys are strings, so other hashable keys are
/// missing (KeyError); lists and dicts are unhashable (TypeError).
pub fn getitem_value<'a>(d: &'a Value, key: &Value) -> Result<&'a Value, Error> {
    match key {
        Value::String(k) => getitem(d, k),
        Value::Array(_) | Value::Object(_) => Err(Error::raised("TypeError")),
        _ if d.is_object() => Err(Error::raised("KeyError")),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `d.get(key)` (`AttributeError` unless `d` is a dict; unhashable keys raise TypeError).
pub fn dict_get<'a>(d: &'a Value, key: &Value) -> Result<Option<&'a Value>, Error> {
    let Value::Object(m) = d else {
        return Err(Error::raised("AttributeError"));
    };
    match key {
        Value::String(k) => Ok(m.get(k)),
        Value::Array(_) | Value::Object(_) => Err(Error::raised("TypeError")),
        _ => Ok(None),
    }
}

/// Is `x` hashable (no lists or dicts)?
pub fn hashable(x: &Value) -> Result<(), Error> {
    match x {
        Value::Array(_) | Value::Object(_) => Err(Error::raised("TypeError")),
        _ => Ok(()),
    }
}

/// `x in items` for a set or dict keys: hashed membership, so 1, 1.0 and True are one key.
pub fn member(items: &[Value], x: &Value) -> Result<bool, Error> {
    hashable(x)?;
    Ok(items.iter().any(|i| eq(i, x)))
}

/// An `OSError` from a file operation, by the subclass Python raises for it.
pub fn os_error(e: &std::io::Error) -> Error {
    use std::io::ErrorKind::*;
    Error::raised(match e.kind() {
        NotFound => "FileNotFoundError",
        PermissionDenied => "PermissionError",
        AlreadyExists => "FileExistsError",
        NotADirectory => "NotADirectoryError",
        IsADirectory => "IsADirectoryError",
        _ => "OSError",
    })
}
