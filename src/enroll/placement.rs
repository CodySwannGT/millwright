//! `scripts/enroll_placement.py`: say whether a project belongs in the factory it is about to
//! join. Advice only. Whoever runs a factory can see everything in it, so a person decides who that
//! may be.

use super::github::people;
use super::{Fail, R};
use crate::ci::same;
use serde_json::{Map, Value, json};

const READS: usize = 12;

/// `owners(sources)`: the GitHub owners of these sources, once each.
fn owners(sources: &[&Value]) -> R<Vec<String>> {
    let mut out: Vec<String> = Vec::new();
    for s in sources {
        let repo = s.get("repo").ok_or(Fail::Other)?;
        let repo = repo.as_str().ok_or(Fail::Other)?;
        let owner = repo.split('/').next().unwrap_or_default().to_string();
        if !out.contains(&owner) {
            out.push(owner);
        }
    }
    out.sort();
    Ok(out)
}

/// A source row, or `None` for a local one.
type Row<'a> = Option<&'a Value>;

/// `viewers(sources, seen)`: the IDs of the people who can open these private repositories, `None`
/// when that cannot be established. `seen` keeps each repository's answer, in the order read.
fn viewers(sources: &[Row], seen: &mut Vec<(Value, Option<Vec<Value>>)>) -> R<Option<Vec<Value>>> {
    if sources.is_empty() {
        return Ok(None);
    }
    // `any(not s or s.get("private") is not True for s in sources)`, in order: a row that is
    // neither falsy nor a dict is an AttributeError.
    for s in sources {
        match s {
            Some(v) if mw_engine::py::truthy(v) => {
                if !v.is_object() {
                    return Err(Fail::Other);
                }
                if v.get("private") != Some(&Value::Bool(true)) {
                    return Ok(None);
                }
            }
            _ => return Ok(None),
        }
    }
    let mut found: Vec<Value> = Vec::new();
    for s in sources {
        let repo = s.unwrap().get("repo").ok_or(Fail::Other)?.clone();
        mw_engine::py::hashable(&repo).map_err(|_| Fail::Other)?;
        let known = seen.iter().position(|(r, _)| same(r, &repo));
        let answer = match known {
            Some(i) => seen[i].1.clone(),
            None => {
                let answer = if seen.len() < READS {
                    match people(&repo) {
                        Ok(ids) => ids,
                        Err(Fail::Invalid(_)) => None,
                        Err(e) => return Err(e),
                    }
                } else {
                    None
                };
                seen.push((repo, answer.clone()));
                answer
            }
        };
        let Some(ids) = answer else {
            return Ok(None);
        };
        for id in ids {
            if !found.iter().any(|x| same(x, &id)) {
                found.push(id);
            }
        }
    }
    Ok(Some(found))
}

fn count(n: usize) -> String {
    if n == 1 {
        "1 person".into()
    } else {
        format!("{n} people")
    }
}

/// `answer(project, here, suggestion, why, action)`.
fn answer(
    project: &str,
    here: &Map<String, Value>,
    suggestion: &str,
    why: Vec<String>,
    action: &str,
) -> Value {
    let mut already: Vec<&String> = here.keys().collect();
    already.sort();
    json!({
        "suggestion": suggestion,
        "question": format!("May everyone who runs this factory see everything in {project}?"),
        "why": why,
        "already_here": already,
        "next": action,
    })
}

/// `advise(project, repos, others)`: compare a project with those already here. `others` maps each
/// one to its GitHub sources, `None` for a local one.
pub(crate) fn advise(
    project: &str,
    repos: &Map<String, Value>,
    others: &Map<String, Value>,
) -> R<Value> {
    let mine: Vec<Row> = repos
        .values()
        .map(|s| s.get("url").is_some().then_some(s))
        .collect();
    if others.is_empty() {
        return Ok(answer(
            project,
            others,
            "here",
            vec!["It is the first project in this factory.".into()],
            "Approve if the answer is yes. Ask again before adding another project.",
        ));
    }
    fn rows(v: &Value) -> R<Vec<Row<'_>>> {
        // The host lists each project's sources. Python would iterate any other shape.
        let Value::Array(items) = v else {
            return Err(Fail::Python("enroll_others_shape"));
        };
        Ok(items.iter().map(|s| (!s.is_null()).then_some(s)).collect())
    }
    let known: Vec<&Value> = mine.iter().flatten().copied().collect();
    let mut here: Vec<&Value> = Vec::new();
    for v in others.values() {
        here.extend(
            rows(v)?
                .into_iter()
                .flatten()
                .filter(|s| mw_engine::py::truthy(s)),
        );
    }
    if !known.is_empty() && !here.is_empty() {
        let (mine_owners, their_owners) = (owners(&known)?, owners(&here)?);
        let lower = |v: &[String]| v.iter().map(|o| o.to_lowercase()).collect::<Vec<_>>();
        let theirs = lower(&their_owners);
        if !lower(&mine_owners).iter().any(|o| theirs.contains(o)) {
            return Ok(answer(
                project,
                others,
                "own_factory",
                vec![format!(
                    "{project} belongs to {} on GitHub. The projects already here belong to {}.",
                    mine_owners.join(", "),
                    their_owners.join(", ")
                )],
                "Set up a separate factory, unless the person responsible confirms that the answer is yes.",
            ));
        }
    }
    let mut seen = Vec::new();
    let mut unknown: Vec<&String> = Vec::new();
    let team = viewers(&mine, &mut seen)?;
    let mut groups: Vec<Vec<Value>> = Vec::new();
    let mut names: Vec<&String> = others.keys().collect();
    names.sort();
    for name in names {
        let group = match &team {
            Some(_) => viewers(&rows(&others[name])?, &mut seen)?,
            None => None,
        };
        match group {
            None => unknown.push(name),
            Some(g) => groups.push(g),
        }
    }
    let mut why = Vec::new();
    if let (false, Some(team)) = (groups.is_empty(), &team) {
        let has = |set: &[Value], v: &Value| set.iter().any(|x| same(x, v));
        let mut union: Vec<&Value> = Vec::new();
        for v in groups.iter().flatten() {
            if !union.iter().any(|x| same(x, v)) {
                union.push(v);
            }
        }
        let outside = union.iter().filter(|v| !has(team, v)).count();
        let inside = team
            .iter()
            .filter(|v| !groups.iter().all(|g| has(g, v)))
            .count();
        if outside > 0 {
            why.push(format!(
                "{} who can open a project already here cannot open {project}.",
                count(outside)
            ));
        }
        if inside > 0 {
            why.push(format!(
                "{} who can open {project} cannot open every project already here.",
                count(inside)
            ));
        }
    }
    if !unknown.is_empty() {
        let list: Vec<&str> = unknown.iter().map(|s| s.as_str()).collect();
        why.push(format!(
            "Could not compare who can open {project} with: {}.",
            list.join(", ")
        ));
    }
    if !why.is_empty() {
        return Ok(answer(
            project,
            others,
            "ask",
            why,
            &format!(
                "Ask the person responsible for {project}. If the answer is no, set up a separate factory for it."
            ),
        ));
    }
    Ok(answer(
        project,
        others,
        "here",
        vec!["The same people can open this project and every project already here.".into()],
        "Approve if the answer is yes.",
    ))
}
