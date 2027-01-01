//! Port of `engine/review_study.py`: compare independent reviews on the same frozen examples,
//! outside live routing. Helper only: `scripts/reviewer.py` calls `historical` and `compare`.

use super::review_protocol::{EFFORTS, packet, validate};
use crate::py;
use mw_store::{Error, require};
use serde_json::{Map, Value, json};
use std::path::Path;

/// `re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", commit)`.
fn commit_id(s: &str) -> bool {
    (s.len() == 40 || s.len() == 64) && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

fn hash(v: &Value) -> Result<String, Error> {
    mw_core::digest(v).map_err(|_| Error::raised("ValueError"))
}

/// `delivery.git(repo, *args, binary=True)`.
fn git(repo: &Path, args: &[&str]) -> Result<Vec<u8>, Error> {
    let Some(repo) = repo.to_str() else {
        return Err(mw_store::Error::new(
            mw_store::FALLBACK,
            "a repository path that is not UTF-8",
        ));
    };
    super::delivery::git_bytes(repo, args, None)
}

/// `delivery.git(repo, *args)`: decoded and stripped.
fn git_text(repo: &Path, args: &[&str]) -> Result<String, Error> {
    let out = git(repo, args)?;
    Ok(py::strip(py::decode(&out)?).to_string())
}

/// `code_review.text(content)`.
fn text(content: &[u8]) -> Result<String, Error> {
    super::code_review::text(content)
}

/// `code_review.material(project, bases, pins, changed)`.
fn material(
    project: &Value,
    bases: &Value,
    pins: &Value,
    changed: &Value,
) -> Result<(Value, Value), Error> {
    super::code_review::material(project, bases, pins, changed)
}

/// `core.safe(value)` for any JSON value.
fn safe(v: &Value) -> Result<String, Error> {
    match v {
        Value::String(s) => {
            mw_store::safe(s)?;
            Ok(s.clone())
        }
        _ => Err(Error::new("invalid_id", "")),
    }
}

/// `historical(repo, base, head, provider, effort)`: the review packet for one frozen range.
pub fn historical(
    repo: &Path,
    base: &Value,
    head: &Value,
    provider: &Value,
    effort: &Value,
) -> Result<Value, Error> {
    safe(provider)?;
    require(
        EFFORTS.iter().any(|e| py::eq(effort, &json!(e))),
        "invalid_effort",
        "",
    )?;
    for commit in [base, head] {
        let Value::String(sha) = commit else {
            // `re.fullmatch(pattern, value)` needs a string.
            return Err(Error::raised("TypeError"));
        };
        let ok = commit_id(sha) && git_text(repo, &["cat-file", "-t", sha])? == "commit";
        require(ok, "invalid_commit", "")?;
    }
    let (Value::String(b), Value::String(h)) = (base, head) else {
        return Err(Error::raised("TypeError"));
    };
    let ok = b != h && git_text(repo, &["merge-base", b, h])? == *b;
    require(ok, "invalid_range", "")?;
    let names = git(
        repo,
        &[
            "diff",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--name-only",
            "-z",
            b,
            h,
            "--",
        ],
    )?;
    let mut parts: Vec<&[u8]> = names.split(|&x| x == 0).collect();
    parts.pop();
    let mut list = Vec::new();
    for name in parts {
        list.push(json!(text(name)?));
    }
    let changed = json!({"repo": list});
    let project = json!({"mirrors": {"repo": repo.to_string_lossy()}, "policy": {}});
    let scope = json!({
        "purpose": "millwright-historical-review-v1", "bases": {"repo": base}, "pins": {"repo": head},
        "provider": provider, "effort": effort,
    });
    let (rules, diffs) = material(&project, &scope["bases"], &scope["pins"], &changed)?;
    packet(&scope, &rules, &diffs)
}

/// `set(values)` with Python's equality, raising TypeError for an unhashable member.
fn distinct(values: &[Value]) -> Result<Vec<Value>, Error> {
    let mut out: Vec<Value> = Vec::new();
    for v in values {
        py::hashable(v)?;
        if !out.iter().any(|x| py::eq(x, v)) {
            out.push(v.clone());
        }
    }
    Ok(out)
}

fn same_set(a: &[Value], b: &[Value]) -> bool {
    a.len() == b.len() && a.iter().all(|x| b.iter().any(|y| py::eq(x, y)))
}

/// `sorted(strings)`.
fn sorted(mut items: Vec<Value>) -> Result<Vec<Value>, Error> {
    for pair in items.windows(2) {
        py::ordering(&pair[0], &pair[1])?;
    }
    py::sort_by_key(&mut items, Value::clone);
    Ok(items)
}

/// `compare(repo, study)`: defect labels and match decisions come from an independent
/// adjudicator, never the reviewer.
pub fn compare(repo: &Path, study: &Value) -> Result<Value, Error> {
    let (cases, arms) = (py::item(study, "cases")?, py::item(study, "arms")?);
    let ok = matches!(cases, Value::Array(c) if !c.is_empty() && c.len() <= 128)
        && matches!(arms, Value::Array(a) if !a.is_empty() && a.len() <= 16);
    require(ok, "invalid_study", "")?;
    let (cases, arms) = (cases.as_array().unwrap(), arms.as_array().unwrap());
    let mut heads_all = Vec::new();
    for case in cases {
        heads_all.push(py::item(case, "head")?.clone());
    }
    let heads = distinct(&heads_all)?;
    let mut any_defects = false;
    if heads.len() == cases.len() {
        for case in cases {
            if py::truthy(py::item(case, "defects")?) {
                any_defects = true;
                break;
            }
        }
    }
    require(
        heads.len() == cases.len() && any_defects,
        "invalid_study",
        "",
    )?;
    let mut seen: Vec<(Value, Value)> = Vec::new();
    let mut results = Vec::new();
    for arm in arms {
        let (provider, effort, runs) = (
            py::item(arm, "provider")?,
            py::item(arm, "effort")?,
            py::item(arm, "runs")?,
        );
        py::hashable(provider)?;
        py::hashable(effort)?;
        let fresh = !seen
            .iter()
            .any(|(p, e)| py::eq(p, provider) && py::eq(e, effort));
        let Value::Object(runs_map) = runs else {
            if fresh {
                return Err(Error::raised("AttributeError"));
            }
            return Err(Error::new("unpaired_review", ""));
        };
        let keys: Vec<Value> = runs_map.keys().map(|k| json!(k)).collect();
        require(fresh && same_set(&keys, &heads), "unpaired_review", "")?;
        seen.push((provider.clone(), effort.clone()));
        let (mut hits, mut misses, mut abstentions, mut duplicates, mut dismissed) =
            (0usize, 0i64, 0usize, 0usize, 0usize);
        let mut outcomes = Vec::new();
        for case in cases {
            let (head, labels) = (py::item(case, "head")?, py::item(case, "defects")?);
            let doc = historical(repo, py::item(case, "base")?, head, provider, effort)?;
            let ok = match labels {
                Value::Object(m) => {
                    let mut ok = true;
                    for (k, v) in m {
                        safe(&json!(k))?;
                        if !py::within(py::item(&doc, "diffs")?, v)? {
                            ok = false;
                            break;
                        }
                    }
                    ok
                }
                _ => false,
            };
            require(ok, "invalid_label", "")?;
            let labels = labels.as_object().unwrap();
            let run = py::value::getitem_value(runs, head)?;
            let mut found: Vec<Value> = Vec::new();
            if run.is_null() {
                abstentions += 1;
            } else {
                let (data, matches) = (py::item(run, "data")?, py::item(run, "matches")?);
                validate(&doc, data)?;
                let listed = py::iterate(py::item(data, "findings")?)?;
                let mut findings: Map<String, Value> = Map::new();
                for f in &listed {
                    findings.insert(hash(f)?, f.clone());
                }
                let Value::Object(matches_map) = matches else {
                    return Err(Error::raised("AttributeError"));
                };
                let ok = findings.len() == listed.len()
                    && findings.len() == matches_map.len()
                    && findings.keys().all(|k| matches_map.contains_key(k));
                require(ok, "unadjudicated_review", "")?;
                for (key, finding) in &findings {
                    let defect = &matches_map[key];
                    if defect.is_null() {
                        dismissed += 1;
                        continue;
                    }
                    py::hashable(defect)?;
                    let label = match defect {
                        Value::String(d) => labels.get(d).unwrap_or(&Value::Null),
                        _ => &Value::Null,
                    };
                    require(
                        py::eq(label, py::item(finding, "path")?),
                        "invalid_match",
                        "",
                    )?;
                    if found.iter().any(|x| py::eq(x, defect)) {
                        duplicates += 1;
                    } else {
                        found.push(defect.clone());
                    }
                }
            }
            hits += found.len();
            misses += labels.len() as i64 - found.len() as i64;
            let missed: Vec<Value> = labels
                .keys()
                .map(|k| json!(k))
                .filter(|k| !found.iter().any(|x| py::eq(x, k)))
                .collect();
            outcomes.push(json!({
                "head": head, "reviewed": !run.is_null(), "detected": sorted(found)?,
                "missed": sorted(missed)?,
            }));
        }
        results.push(json!({
            "provider": provider, "effort": effort, "detected": hits, "missed": misses,
            "skipped": abstentions, "dismissed": dismissed, "duplicates": duplicates,
            "outcomes": outcomes,
        }));
    }
    Ok(json!({
        "study": hash(study)?, "cases": hash(&Value::Array(cases.clone()))?, "results": results,
        "live_routing": false,
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Outcomes of `review_study.compare` and `historical` from Python 3.14, including a failing
    /// Git read of /nonexistent (`tests/vectors/review_study.py`).
    #[test]
    fn validation_matches_python() {
        let vectors = include_str!("../../tests/vectors/review_study.json");
        let cases: Vec<Value> = serde_json::from_str(vectors).unwrap();
        assert!(cases.len() >= 10);
        for case in cases {
            let got = match case["fn"].as_str().unwrap() {
                "compare" => compare(Path::new("/nonexistent"), &case["study"]),
                _ => {
                    let a = &case["args"];
                    historical(Path::new("/nonexistent"), &a[0], &a[1], &a[2], &a[3])
                }
            };
            let shown = match got {
                Ok(v) => json!({"ok": v}),
                Err(e) if e.code == mw_store::FALLBACK => json!({"pending": e.message}),
                Err(e) => match e.exception {
                    Some(name) => json!({"exception": name}),
                    None => json!({"error": e.code}),
                },
            };
            assert_eq!(shown, case["expect"], "{case}");
        }
    }
}
