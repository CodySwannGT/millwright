//! Port of `engine/delivery_inputs.py`: read pinned blobs in bounded batches. Never send omitted
//! inputs to a worker or verifier. Helper-only: `delivery`, `delivery_checks`, `execution`,
//! `economy`, `code_review`, `worker_chunks`, `worker_capacity` and `ticket_refinement` call it.
//!
//! `git(root, args, data)` stands for Python's `git(root, *args, binary=True, data=data)`: it runs
//! git in `root` and returns stdout bytes. `entries` is a Python generator; here it calls `visit`
//! for each row as Python's consumer would receive it, so reads and errors interleave the same way.

use super::quality_assets;
use crate::py;
use crate::pylib::re::Regex;
use mw_store::{Error, require};
use serde_json::{Map, Value, json};
use std::collections::{HashMap, HashSet};
use std::path::Path;
use std::sync::LazyLock;

/// `git(root, *args, binary=True, data=...)`: run git in `root` and return its stdout bytes.
pub type Git<'a> = dyn FnMut(&Value, &[Value], Option<&[u8]>) -> Result<Vec<u8>, Error> + 'a;

/// One `identities` answer: a path and its blob ID, or `None` when the pin lacks the path.
pub type Identity = (String, Option<Vec<u8>>);

/// One source row: mirror root, `repo/path`, permission bits, blob ID and size.
pub type Row = (Value, String, i64, Vec<u8>, i64);

/// `delivery_checks.PRIVATE`, with Python's `fullmatch` semantics.
static PRIVATE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::icase(r"(^|/)(\.env(?:\..*)?|\.git|\.npmrc|\.netrc|id_rsa|[^/]+\.(?:pem|p12|key))($|/)")
});
static OID: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[0-9a-f]{40}(?:[0-9a-f]{24})?"));

/// `path_text(raw)`: decode a byte path or NUL-delimited list without aliasing any Git name.
pub fn path_text(raw: &[u8]) -> Result<&str, Error> {
    std::str::from_utf8(raw).map_err(|_| {
        Error::new(
            "unsupported_path_encoding",
            "Git path is not UTF-8. See quality.inventory for skipped paths.",
        )
    })
}

/// `paths(root, pin, git)`: every name in the pinned tree, as text.
pub fn paths(root: &Value, pin: &Value, git: &mut Git) -> Result<Vec<String>, Error> {
    let raw = git(
        root,
        &[
            json!("ls-tree"),
            json!("--name-only"),
            json!("-rz"),
            pin.clone(),
        ],
        None,
    )?;
    let text = path_text(&raw)?;
    let mut names: Vec<String> = text.split('\0').map(str::to_string).collect();
    names.pop();
    Ok(names)
}

/// `limits(policy)`: source bytes, check memory MiB and scratch MiB.
pub fn limits(policy: &Value) -> Result<(i64, i64, i64), Error> {
    let number = |key: &str, default: i64, maximum: i64| -> Result<i64, Error> {
        let fallback = json!(default);
        let value = py::get(policy, key, &fallback)?;
        // type(value) is int: never bool or float. Integers beyond 64 bits exceed every maximum.
        let n = match value {
            Value::Number(n) if n.is_i64() || n.is_u64() => n.as_i64(),
            _ => None,
        };
        match n {
            Some(n) if 1 <= n && n <= maximum => Ok(n),
            _ => Err(Error::new("invalid_resource_limit", key)),
        }
    };
    let memory = number("check_memory_mib", 512, 3072)?;
    require(memory >= 6, "invalid_resource_limit", "check_memory_mib")?;
    let exec = py::get(policy, "check_scratch_exec", &Value::Bool(false))?;
    require(
        exec.is_boolean(),
        "invalid_resource_limit",
        "check_scratch_exec",
    )?;
    let scratch = number("check_scratch_mib", 196, memory)?;
    Ok((number("source_mib", 96, 512)? << 20, memory, scratch))
}

/// `repo in container` for a string `repo`: dict keys, list items or a substring.
fn contains(container: &Value, item: &str) -> Result<bool, Error> {
    match container {
        Value::Object(_) | Value::Array(_) | Value::String(_) => {
            Ok(py::contains(container, &json!(item)))
        }
        _ => Err(Error::raised("TypeError")),
    }
}

/// `project.get("policy", {})`.
fn policy(project: &Value) -> Result<Value, Error> {
    let empty = json!({});
    Ok(py::get(project, "policy", &empty)?.clone())
}

/// `exclusions(project)`: owner-declared private inputs, `repo/path` to the pinned blob ID.
pub fn exclusions(project: &Value) -> Result<Map<String, Value>, Error> {
    let empty = json!({});
    let policy = policy(project)?;
    let omitted = py::get(&policy, "omit_private", &empty)?;
    let Value::Object(omitted) = omitted else {
        return Err(Error::new("invalid_private_inputs", ""));
    };
    for (path, oid) in omitted {
        let (repo, rel) = match path.split_once('/') {
            Some((r, rest)) => (r, rest),
            None => (path.as_str(), ""),
        };
        let ok = contains(py::item(project, "mirrors")?, repo)?
            && !rel.is_empty()
            && PRIVATE
                .fullmatch(rel.rsplit('/').next().unwrap_or(rel))
                .is_some()
            && !rel
                .split('/')
                .any(|p| matches!(p, "" | "." | ".." | ".git"))
            && oid.as_str().is_some_and(|o| OID.fullmatch(o).is_some());
        require(ok, "invalid_private_inputs", path)?;
    }
    Ok(omitted.clone())
}

/// `bytes.split()` with no separator: runs of ASCII whitespace separate fields.
fn split_bytes(b: &[u8]) -> Vec<&[u8]> {
    b.split(|c| matches!(c, b' ' | b'\t' | b'\n' | b'\r' | b'\x0b' | b'\x0c'))
        .filter(|p| !p.is_empty())
        .collect()
}

/// `int(b)` for the decimal digits git prints, with Python's surrounding whitespace allowed.
fn int_bytes(b: &[u8]) -> Result<i64, Error> {
    let text = std::str::from_utf8(b).map_err(|_| Error::raised("ValueError"))?;
    let text = text.trim_matches(|c: char| c.is_ascii_whitespace());
    let digits = text.strip_prefix('+').unwrap_or(text);
    if digits.is_empty()
        || !digits.bytes().all(|c| c.is_ascii_digit() || c == b'_')
        || digits.starts_with('_')
        || digits.ends_with('_')
        || digits.contains("__")
    {
        return Err(Error::raised("ValueError"));
    }
    digits
        .replace('_', "")
        .parse()
        .map_err(|_| Error::raised("ValueError"))
}

/// `int(mode[-3:], 8)`.
fn octal(b: &[u8]) -> Result<i64, Error> {
    let tail = &b[b.len().saturating_sub(3)..];
    let text = std::str::from_utf8(tail).map_err(|_| Error::raised("ValueError"))?;
    i64::from_str_radix(text, 8).map_err(|_| Error::raised("ValueError"))
}

/// `spoken(project, pins)`: the repositories that these revisions speak of, with their mirrors. One
/// that joined the project later is not among them.
pub fn spoken(project: &Value, pins: &Value) -> Result<Map<String, Value>, Error> {
    let Value::Object(mirrors) = py::item(project, "mirrors")? else {
        return Err(Error::raised("AttributeError"));
    };
    let Value::Object(pins) = pins else {
        return Err(Error::raised("AttributeError"));
    };
    let empty = json!({});
    let Value::Object(joined) = py::get(project, "joined", &empty)? else {
        return Err(Error::raised("AttributeError"));
    };
    let mut later: Vec<&String> = mirrors.keys().filter(|k| !pins.contains_key(*k)).collect();
    later.sort();
    let names: Vec<&str> = later.iter().map(|k| k.as_str()).collect();
    require(
        later.iter().all(|k| joined.contains_key(*k)),
        "missing_revision",
        &names.join(", "),
    )?;
    Ok(mirrors
        .iter()
        .filter(|(name, _)| pins.contains_key(*name))
        .map(|(k, v)| (k.clone(), v.clone()))
        .collect())
}

/// `entries(project, pins, git)`: every pinned regular file in budget, as `visit` receives it.
/// Preserved assets are checked against their pinned identity and omitted; owner-declared private
/// inputs must still match their pinned blob.
pub fn entries(
    project: &Value,
    pins: &Value,
    git: &mut Git,
    visit: &mut dyn FnMut(&mut Git, Row) -> Result<(), Error>,
) -> Result<(), Error> {
    let limit = limits(&policy(project)?)?.0;
    let there = spoken(project, pins)?;
    let omitted: Map<String, Value> = exclusions(project)?
        .into_iter()
        .filter(|(path, _)| there.contains_key(path.split('/').next().unwrap_or(path)))
        .collect();
    let mut missing: HashSet<String> = omitted.keys().cloned().collect();
    let empty = json!({});
    let assets = py::get(project, "preserved_assets", &empty)?.clone();
    let (mut total, mut count) = (0i64, 0i64);
    for (key, root) in &there {
        // dict(assets.get(key, {})): owner manifests are always dicts (quality_assets.validate).
        let mut preserved = match py::get(&assets, key, &empty)? {
            Value::Object(m) => m.clone(),
            _ => return Err(Error::raised("TypeError")),
        };
        let pin = py::value::getitem(pins, key)?.clone();
        let out = git(root, &[json!("ls-tree"), json!("-rzl"), pin], None)?;
        let mut rows: Vec<&[u8]> = out.split(|b| *b == 0).collect();
        rows.pop();
        for row in rows {
            let Some(tab) = row.iter().position(|b| *b == b'\t') else {
                return Err(Error::raised("ValueError"));
            };
            let (meta, path) = (&row[..tab], &row[tab + 1..]);
            let fields = split_bytes(meta);
            let [mode, kind, oid, size] = fields[..] else {
                return Err(Error::raised("ValueError"));
            };
            let path = path_text(path)?.to_string();
            if let Some(expected) = preserved.shift_remove(&path) {
                quality_assets::pinned(mode, kind, oid, &expected)?;
                continue;
            }
            let name = format!("{key}/{path}");
            require(
                (mode == b"100644" || mode == b"100755") && kind == b"blob",
                "unsupported_file",
                &name,
            )?;
            if let Some(expected) = omitted.get(&name) {
                let oid = py::decode(oid)?;
                require(
                    py::eq(&json!(oid), expected),
                    "private_input_changed",
                    &name,
                )?;
                missing.remove(&name);
                continue;
            }
            count += 1;
            total += int_bytes(size)?;
            require(total < limit && count <= 20000, "source_budget", "")?;
            let row = (
                root.clone(),
                name,
                octal(mode)?,
                oid.to_vec(),
                int_bytes(size)?,
            );
            visit(git, row)?;
        }
        require(preserved.is_empty(), "preserved_asset_changed", "")?;
    }
    let first = missing.iter().min().cloned().unwrap_or_default();
    require(missing.is_empty(), "private_input_changed", &first)
}

/// `earlier(project, pins, git, paths)`: these files as they were at earlier revisions, as far as
/// they were there. Today's rules do not judge that source.
pub fn earlier(
    project: &Value,
    pins: &Value,
    git: &mut Git,
    paths: &HashSet<String>,
) -> Result<Vec<(String, i64, Vec<u8>)>, Error> {
    let limit = limits(&policy(project)?)?.0;
    let mut rows: Vec<Row> = Vec::new();
    for (key, root) in spoken(project, pins)? {
        let pin = py::value::getitem(pins, &key)?.clone();
        let out = git(&root, &[json!("ls-tree"), json!("-rzl"), pin], None)?;
        let mut lines: Vec<&[u8]> = out.split(|b| *b == 0).collect();
        lines.pop();
        for row in lines {
            let Some(tab) = row.iter().position(|b| *b == b'\t') else {
                return Err(Error::raised("ValueError"));
            };
            let (meta, path) = (&row[..tab], &row[tab + 1..]);
            let fields = split_bytes(meta);
            let [mode, _kind, oid, size] = fields[..] else {
                return Err(Error::raised("ValueError"));
            };
            let name = format!("{key}/{}", String::from_utf8_lossy(path));
            if paths.contains(&name)
                && (mode == b"100644" || mode == b"100755")
                && int_bytes(size)? < limit
            {
                rows.push((
                    root.clone(),
                    name,
                    octal(mode)?,
                    oid.to_vec(),
                    int_bytes(size)?,
                ));
            }
        }
    }
    read(git, &mut |git, visit| {
        for row in rows.drain(..) {
            visit(git, row)?;
        }
        Ok(())
    })
}

/// `source(project, pins, git, include=None)`: pinned file bytes by `repo/path`, in Git order,
/// read with `git cat-file --batch` in batches of at most 16 MiB per mirror.
pub fn source(
    project: &Value,
    pins: &Value,
    git: &mut Git,
    include: Option<&HashSet<String>>,
) -> Result<Vec<(String, i64, Vec<u8>)>, Error> {
    read(git, &mut |git, visit| {
        entries(project, pins, git, &mut |git, row| {
            if include.is_some_and(|names| !names.contains(&row.1)) {
                return Ok(());
            }
            visit(git, row)
        })
    })
}

type Visit<'a> = dyn FnMut(&mut Git, Row) -> Result<(), Error> + 'a;

/// `read(rows, git)`: the bytes of these rows, as `rows` gives them to `visit`.
fn read(
    git: &mut Git,
    rows: &mut dyn FnMut(&mut Git, &mut Visit) -> Result<(), Error>,
) -> Result<Vec<(String, i64, Vec<u8>)>, Error> {
    let mut files: Vec<(String, i64, Vec<u8>)> = Vec::new();
    let mut index: HashMap<String, usize> = HashMap::new();
    let mut load = |git: &mut Git, batch: &[Row]| -> Result<(), Error> {
        let data: Vec<u8> = batch
            .iter()
            .flat_map(|row| row.3.iter().copied().chain(*b"\n"))
            .collect();
        let buf = git(
            &batch[0].0,
            &[json!("cat-file"), json!("--batch")],
            Some(&data),
        )?;
        let mut start = 0usize;
        for (_, name, mode, oid, size) in batch {
            let mut header = oid.clone();
            header.extend_from_slice(b" blob ");
            header.extend_from_slice(size.to_string().as_bytes());
            header.push(b'\n');
            require(
                start <= buf.len() && buf[start..].starts_with(&header),
                "invalid_source",
                name,
            )?;
            start += header.len();
            let end = start + *size as usize;
            require(
                buf.get(end..end + 1) == Some(b"\n".as_slice()),
                "invalid_source",
                name,
            )?;
            let entry = (name.clone(), *mode, buf[start..end].to_vec());
            match index.get(name) {
                Some(&i) => files[i] = entry,
                None => {
                    index.insert(name.clone(), files.len());
                    files.push(entry);
                }
            }
            start = end + 1;
        }
        require(start == buf.len(), "invalid_source", "")
    };
    let mut batch: Vec<Row> = Vec::new();
    let mut total = 0i64;
    rows(git, &mut |git, row| {
        if !batch.is_empty() && (!py::eq(&batch[0].0, &row.0) || total + row.4 > 16 << 20) {
            load(git, &batch)?;
            batch.clear();
            total = 0;
        }
        total += row.4;
        batch.push(row);
        Ok(())
    })?;
    if !batch.is_empty() {
        load(git, &batch)?;
    }
    Ok(files)
}

/// `p.partition("/")[2]`.
fn after_slash(p: &str) -> &str {
    p.split_once('/').map_or("", |(_, rest)| rest)
}

/// `checkout(project, bases, branch, folders, git)`: one worktree per mirror, with private inputs
/// and preserved assets never written to disk.
pub fn checkout(
    project: &Value,
    bases: &Value,
    branch: &str,
    folders: &[(String, std::path::PathBuf)],
    git: &mut Git,
) -> Result<(), Error> {
    let omitted = exclusions(project)?;
    let empty = json!({});
    let assets = py::get(project, "preserved_assets", &empty)?.clone();
    if !omitted.is_empty() || py::truthy(&assets) {
        // Verify every omitted blob before creating any worktree.
        entries(project, bases, git, &mut |_, _| Ok(()))?;
    }
    for (key, folder) in folders {
        let prefix = format!("{key}/");
        let mut hidden: Vec<String> = omitted
            .keys()
            .filter(|p| p.starts_with(&prefix))
            .map(|p| after_slash(p).to_string())
            .collect();
        match py::get(&assets, key, &empty)? {
            Value::Object(m) => hidden.extend(m.keys().cloned()),
            Value::Array(items) => {
                for item in items {
                    hidden.push(
                        item.as_str()
                            .ok_or_else(|| Error::raised("TypeError"))?
                            .into(),
                    );
                }
            }
            _ => return Err(Error::raised("TypeError")),
        }
        let base = py::value::getitem(bases, key)?.clone();
        let mirror = py::value::getitem(py::item(project, "mirrors")?, key)?.clone();
        let folder_text = json!(folder.to_string_lossy());
        let mut args = vec![json!("worktree"), json!("add")];
        if !hidden.is_empty() {
            args.push(json!("--no-checkout"));
        }
        args.extend([
            json!("-b"),
            json!(branch),
            folder_text.clone(),
            base.clone(),
        ]);
        git(&mirror, &args, None)?;
        if !hidden.is_empty() {
            git(&folder_text, &[json!("read-tree"), base], None)?;
            let data: Vec<u8> = hidden.iter().flat_map(|p| p.bytes().chain([0])).collect();
            git(
                &folder_text,
                &[
                    json!("update-index"),
                    json!("--skip-worktree"),
                    json!("-z"),
                    json!("--stdin"),
                ],
                Some(&data),
            )?;
            git(
                &folder_text,
                &[json!("checkout-index"), json!("--all")],
                None,
            )?;
            require(
                !hidden.iter().any(|path| exists(&folder.join(path))),
                "private_input_exposed",
                "",
            )?;
        }
    }
    Ok(())
}

/// `Path.exists()`: follows links; any error reads as absent.
fn exists(path: &Path) -> bool {
    std::fs::metadata(path).is_ok()
}

/// `identities(root, pin, names, git)`: literal entries from one tree, including mode and object
/// type (`None` when absent). A parent pathspec can hide or expand a child, so each depth is
/// queried separately, with argument bytes bounded independently of the repository's size.
pub fn identities(
    root: &Value,
    pin: &Value,
    names: &[String],
    git: &mut Git,
) -> Result<Vec<Identity>, Error> {
    let mut result: Vec<(String, Option<Vec<u8>>)> = Vec::new();
    let mut position: HashMap<String, usize> = HashMap::new();
    for name in names {
        if !position.contains_key(name) {
            position.insert(name.clone(), result.len());
            result.push((name.clone(), None));
        }
    }
    let mut sorted: Vec<&String> = position.keys().collect();
    sorted.sort();
    let mut depths: Vec<usize> = Vec::new();
    let mut by_depth: HashMap<usize, Vec<String>> = HashMap::new();
    for name in sorted {
        let depth = name.matches('/').count();
        if !by_depth.contains_key(&depth) {
            depths.push(depth);
        }
        by_depth.entry(depth).or_default().push(name.clone());
    }
    let mut load = |git: &mut Git, batch: &HashSet<String>| -> Result<(), Error> {
        let mut ordered: Vec<&String> = batch.iter().collect();
        ordered.sort();
        let mut args = vec![json!("ls-tree"), json!("-z"), pin.clone(), json!("--")];
        args.extend(ordered.iter().map(|n| json!(format!(":(literal){n}"))));
        let data = git(root, &args, None)?;
        if data.is_empty() {
            return Ok(());
        }
        require(data.ends_with(b"\0"), "invalid_source", "")?;
        for row in data[..data.len() - 1].split(|b| *b == 0) {
            let Some(tab) = row.iter().position(|b| *b == b'\t') else {
                return Err(Error::raised("ValueError"));
            };
            let (entry, path) = (&row[..tab], &row[tab + 1..]);
            let key = path_text(path)?.to_string();
            let fresh = batch.contains(&key) && result[position[&key]].1.is_none();
            require(fresh, "invalid_source", &key)?;
            result[position[&key]].1 = Some(entry.to_vec());
        }
        Ok(())
    };
    for depth in depths {
        let mut batch: HashSet<String> = HashSet::new();
        let mut size = 0usize;
        for name in &by_depth[&depth] {
            let cost = name.len() + 32;
            if !batch.is_empty() && size + cost > 48 << 10 {
                load(git, &batch)?;
                batch.clear();
                size = 0;
            }
            batch.insert(name.clone());
            size += cost;
        }
        load(git, &batch)?;
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, unhex, vectors};

    fn hex(b: &[u8]) -> String {
        b.iter().map(|x| format!("{x:02x}")).collect()
    }

    #[test]
    fn matches_python_vectors() {
        for case in vectors("delivery_inputs") {
            let a = &case["args"];
            let name = case["fn"].as_str().unwrap();
            if name == "limits" {
                check(&case, limits(&a[0]).map(|(s, m, x)| json!([s, m, x])));
                continue;
            }
            if name == "exclusions" {
                check(&case, exclusions(&a[0]).map(Value::Object));
                continue;
            }
            let mut replies: Vec<Vec<u8>> = a[3]
                .as_array()
                .unwrap()
                .iter()
                .map(|r| unhex(r.as_str().unwrap()))
                .collect();
            replies.reverse();
            let mut calls = Vec::new();
            let mut git = |root: &Value, args: &[Value], data: Option<&[u8]>| {
                calls.push(json!([
                    py::str(root),
                    args.iter().map(py::str).collect::<Vec<_>>(),
                    data.map(hex)
                ]));
                replies
                    .pop()
                    .ok_or_else(|| Error::new("git_failed", "no reply"))
            };
            let (project, pins, extra) = (&a[0], &a[1], &a[2]);
            let got = match name {
                "entries" => {
                    let mut rows = Vec::new();
                    entries(project, pins, &mut git, &mut |_, r| {
                        rows.push(json!([py::str(&r.0), r.1, r.2, hex(&r.3), r.4]));
                        Ok(())
                    })
                    .map(|()| json!(rows))
                }
                "source" => {
                    let include: Option<HashSet<String>> = extra.get(0).map(|names| {
                        names
                            .as_array()
                            .unwrap()
                            .iter()
                            .map(|n| n.as_str().unwrap().to_string())
                            .collect()
                    });
                    source(project, pins, &mut git, include.as_ref()).map(|files| {
                        let mut out = Map::new();
                        for (name, mode, data) in files {
                            out.insert(name, json!([mode, hex(&data)]));
                        }
                        Value::Object(out)
                    })
                }
                "checkout" => {
                    let folders: Vec<(String, std::path::PathBuf)> = extra[1]
                        .as_object()
                        .unwrap()
                        .iter()
                        .map(|(k, v)| (k.clone(), v.as_str().unwrap().into()))
                        .collect();
                    checkout(
                        project,
                        pins,
                        extra[0].as_str().unwrap(),
                        &folders,
                        &mut git,
                    )
                    .map(|()| Value::Null)
                }
                _ => {
                    let names: Vec<String> = extra[1]
                        .as_array()
                        .unwrap()
                        .iter()
                        .map(|n| n.as_str().unwrap().to_string())
                        .collect();
                    identities(&extra[0], pins, &names, &mut git).map(|found| {
                        let mut out = Map::new();
                        for (name, entry) in found {
                            out.insert(name, entry.map_or(Value::Null, |e| json!(hex(&e))));
                        }
                        Value::Object(out)
                    })
                }
            };
            check(&case, got);
            assert_eq!(json!(calls), case["calls"], "calls of {case}");
        }
    }
}
