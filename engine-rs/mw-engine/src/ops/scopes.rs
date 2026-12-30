//! `engine/scopes.py`: compare fnmatch path languages for project admission, reservation and actual
//! edits. Helper only; it owns no operations.

use crate::py;
use crate::py::fnmatch::{self, Item};
use mw_store::Error;
use serde_json::Value;
use std::collections::{BTreeSet, HashSet};

/// `qualified(pattern)`.
pub fn qualified(pattern: &str) -> String {
    // Legacy bare names match files in any project root. A qualified rule
    // never also matches a path with an extra repository prefix.
    if pattern.contains('/') {
        pattern.to_string()
    } else {
        format!("*/{pattern}")
    }
}

/// `qualified(x)` for any value: a string, or a list or dict that holds "/" (returned unchanged,
/// so the TypeError comes only when it is hashed or matched), or a TypeError now.
enum Rule {
    Text(String),
    Unhashable,
}

fn qualify(v: &Value) -> Result<Rule, Error> {
    match v {
        Value::String(s) => Ok(Rule::Text(qualified(s))),
        Value::Array(_) | Value::Object(_) if py::contains(v, &Value::from("/")) => {
            Ok(Rule::Unhashable)
        }
        _ => Err(Error::raised("TypeError")),
    }
}

/// Python iteration of a value: list items, string characters or dict keys.
fn items(v: &Value) -> Result<Vec<Value>, Error> {
    match v {
        Value::Array(a) => Ok(a.clone()),
        Value::String(s) => Ok(s.chars().map(|c| Value::String(c.to_string())).collect()),
        Value::Object(m) => Ok(m.keys().map(|k| Value::String(k.clone())).collect()),
        _ => Err(Error::raised("TypeError")),
    }
}

/// `matches(path, patterns)`.
pub fn matches(path: &str, patterns: &Value) -> Result<bool, Error> {
    for rule in items(patterns)? {
        match qualify(&rule)? {
            Rule::Text(rule) => {
                if fnmatch::fnmatchcase(path, &rule)? {
                    return Ok(true);
                }
            }
            Rule::Unhashable => return Err(Error::raised("TypeError")),
        }
    }
    Ok(false)
}

/// `tokens(pattern)`: single characters, or a whole bracket set.
pub fn tokens(pattern: &str) -> Vec<String> {
    let p: Vec<char> = pattern.chars().collect();
    let starts = |at: usize, c: char| p.get(at) == Some(&c);
    let mut out = Vec::new();
    let mut i = 0;
    while i < p.len() {
        let mut j = i + 1;
        if p[i] == '[' {
            let mut k = j + usize::from(starts(j, '!'));
            k += usize::from(starts(k, ']'));
            if let Some(end) = (k..p.len()).find(|&x| p[x] == ']') {
                j = end + 1;
            }
        }
        out.push(p[i..j].iter().collect());
        i = j;
    }
    out
}

/// A set of positions `(pattern, index)` in the token lists, as Python's frozensets.
type States = BTreeSet<(usize, usize)>;

struct Walk {
    /// Each distinct pattern's tokens, compiled: one element per token.
    patterns: Vec<Vec<Item>>,
}

impl Walk {
    fn closure(&self, states: States) -> States {
        let mut result = states.clone();
        for (p, mut i) in states {
            let pattern = &self.patterns[p];
            while i < pattern.len() && pattern[i] == Item::Star {
                i += 1;
                result.insert((p, i));
            }
        }
        result
    }

    fn advance(&self, states: &States, c: u32) -> States {
        let mut next = States::new();
        for &(p, i) in states {
            let pattern = &self.patterns[p];
            if i == pattern.len() {
                continue;
            }
            if pattern[i] == Item::Star {
                next.insert((p, i));
            } else if pattern[i].accepts(c) {
                next.insert((p, i + 1));
            }
        }
        self.closure(next)
    }

    fn accepts(&self, states: &States) -> bool {
        states.iter().any(|&(p, i)| i == self.patterns[p].len())
    }
}

fn compile_tokens(pattern: &str) -> Result<Vec<Item>, Error> {
    let mut out = Vec::new();
    for token in tokens(pattern) {
        // Each token translates to exactly one element.
        out.extend(fnmatch::compile(&token)?);
    }
    Ok(out)
}

/// `witness(pattern, rules, intersection)`: does any path match pattern AND (rules if intersection
/// else NOT rules)?
///
/// A product walk compares even patterns that overlap only on future files. Literal and bracket
/// endpoints partition Unicode into equivalent inputs. If the work bound is exhausted, assume a
/// conflict or refuse expansion. Python caches results (`lru_cache`); the answer is the same.
pub fn witness(pattern: &str, rules: &[String], intersection: bool) -> Result<bool, Error> {
    if rules.iter().any(|r| r == pattern) {
        return Ok(intersection);
    }
    if !pattern.chars().any(|c| matches!(c, '*' | '?' | '[')) {
        let mut any = false;
        for r in rules {
            if fnmatch::fnmatchcase(pattern, r)? {
                any = true;
                break;
            }
        }
        return Ok(any == intersection);
    }
    if rules.iter().map(|r| py::len(r)).sum::<usize>() + py::len(pattern) > 8192 {
        return Ok(true);
    }
    let mut alphabet: BTreeSet<u32> = BTreeSet::from([1]);
    for part in std::iter::once(pattern).chain(rules.iter().map(String::as_str)) {
        for c in part.chars() {
            let c = c as u32;
            alphabet.insert(c);
            if c < 0x10ffff {
                alphabet.insert(c + 1);
            }
        }
    }
    let mut walk = Walk {
        patterns: vec![compile_tokens(pattern)?],
    };
    let mut right = States::new();
    let mut distinct: Vec<&str> = Vec::new();
    for r in rules {
        let id = match distinct.iter().position(|d| d == r) {
            Some(at) => at + 1,
            None => {
                distinct.push(r);
                walk.patterns.push(compile_tokens(r)?);
                distinct.len()
            }
        };
        right.insert((id, 0));
    }
    let left = walk.closure(States::from([(0, 0)]));
    let right = walk.closure(right);
    let mut seen: HashSet<(States, States)> = HashSet::from([(left.clone(), right.clone())]);
    let mut pending = vec![(left, right)];
    let mut budget: i64 = 500_000;
    while let Some((a, b)) = pending.pop() {
        if walk.accepts(&a) && walk.accepts(&b) == intersection {
            return Ok(true);
        }
        budget -= (alphabet.len() * (a.len() + b.len())) as i64;
        if budget < 0 {
            return Ok(true);
        }
        for &c in &alphabet {
            let x = walk.advance(&a, c);
            if x.is_empty() {
                continue;
            }
            let y = walk.advance(&b, c);
            if (!y.is_empty() || !intersection) && !seen.contains(&(x.clone(), y.clone())) {
                seen.insert((x.clone(), y.clone()));
                pending.push((x, y));
            }
        }
    }
    Ok(false)
}

/// `tuple(map(qualified, allowed))`, with the TypeError an unhashable rule raises at first use.
fn rules(allowed: &Value) -> Result<Result<Vec<String>, Error>, Error> {
    let mut out = Vec::new();
    let mut unhashable = false;
    for v in items(allowed)? {
        match qualify(&v)? {
            Rule::Text(s) => out.push(s),
            Rule::Unhashable => unhashable = true,
        }
    }
    Ok(if unhashable {
        Err(Error::raised("TypeError"))
    } else {
        Ok(out)
    })
}

fn pattern(p: &Value) -> Result<String, Error> {
    match qualify(p)? {
        Rule::Text(s) => Ok(s),
        Rule::Unhashable => Err(Error::raised("TypeError")),
    }
}

/// `within(request, allowed)`: every requested pattern stays inside the allowed language.
pub fn within(request: &Value, allowed: &Value) -> Result<bool, Error> {
    let rules = rules(allowed)?;
    for p in items(request)? {
        let p = pattern(&p)?;
        if witness(&p, rules.as_ref().map_err(Clone::clone)?, false)? {
            return Ok(false);
        }
    }
    Ok(true)
}

/// `overlaps(left, right)`: some path could match both languages.
pub fn overlaps(left: &Value, right: &Value) -> Result<bool, Error> {
    let rules = rules(right)?;
    for p in items(left)? {
        let p = pattern(&p)?;
        if witness(&p, rules.as_ref().map_err(Clone::clone)?, true)? {
            return Ok(true);
        }
    }
    Ok(false)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::testkit::{check, vectors};

    #[test]
    fn matches_python_vectors() {
        for case in vectors("scopes") {
            let args = &case["args"];
            let got = match case["fn"].as_str().unwrap() {
                "matches" => matches(args[0].as_str().unwrap(), &args[1]).map(Value::from),
                "within" => within(&args[0], &args[1]).map(Value::from),
                "overlaps" => overlaps(&args[0], &args[1]).map(Value::from),
                "tokens" => Ok(Value::from(tokens(args[0].as_str().unwrap()))),
                other => panic!("{other}"),
            };
            check(&case, got);
        }
    }
}
