//! `fnmatch.fnmatchcase` as Python 3.14 translates it: the pattern becomes a regular expression
//! (`fnmatch._translate`), whose bracket sets `re` then parses. Both steps are reproduced here,
//! including the removal of empty ranges and the escaping of set operations, so a bracket set
//! matches exactly the characters Python's compiled set matches. Names are code points (`u32`) so a
//! single surrogate, which Python strings can hold, can be matched too.

use mw_store::Error;

/// One element of a translated pattern. Every element but `Star` matches exactly one character.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Item {
    /// `*`: any run of characters, newlines and slashes included.
    Star,
    /// `?`, or `[!]` after an empty range was removed: any single character.
    Any,
    /// A set that lost every member: `(?!)`, never matches.
    Never,
    Lit(u32),
    /// `[...]`: members as inclusive ranges, a lone character as `(c, c)`.
    Set {
        negate: bool,
        members: Vec<(u32, u32)>,
    },
}

impl Item {
    /// Does this single-character element match `c`? (`Star` matches any one character too.)
    pub fn accepts(&self, c: u32) -> bool {
        match self {
            Item::Star | Item::Any => true,
            Item::Never => false,
            Item::Lit(x) => *x == c,
            Item::Set { negate, members } => {
                members.iter().any(|(lo, hi)| *lo <= c && c <= *hi) != *negate
            }
        }
    }
}

/// `fnmatch._translate(pat)`, as a list of elements instead of regular expression text.
pub fn compile(pat: &str) -> Result<Vec<Item>, Error> {
    let pat: Vec<char> = pat.chars().collect();
    let n = pat.len();
    let mut out = Vec::new();
    let mut i = 0;
    while i < n {
        let c = pat[i];
        i += 1;
        if c == '*' {
            out.push(Item::Star);
            while i < n && pat[i] == '*' {
                i += 1;
            }
        } else if c == '?' {
            out.push(Item::Any);
        } else if c == '[' {
            let mut j = i;
            if j < n && pat[j] == '!' {
                j += 1;
            }
            if j < n && pat[j] == ']' {
                j += 1;
            }
            while j < n && pat[j] != ']' {
                j += 1;
            }
            if j >= n {
                out.push(Item::Lit('[' as u32));
                continue;
            }
            let stuff = bracket(&pat, i, j)?;
            i = j + 1;
            if stuff.is_empty() {
                out.push(Item::Never);
            } else if stuff == ['!'] {
                out.push(Item::Any);
            } else {
                // Escape set operations (&&, ~~ and ||).
                let mut s: Vec<char> = Vec::with_capacity(stuff.len());
                for ch in stuff {
                    if matches!(ch, '&' | '~' | '|') {
                        s.push('\\');
                    }
                    s.push(ch);
                }
                if s[0] == '!' {
                    s[0] = '^';
                } else if s[0] == '^' || s[0] == '[' {
                    s.insert(0, '\\');
                }
                out.push(set(&s)?);
            }
        } else {
            out.push(Item::Lit(c as u32));
        }
    }
    Ok(out)
}

/// The escaped text of a bracket set `pat[i:j]`, as `_translate` builds it.
fn bracket(pat: &[char], i: usize, j: usize) -> Result<Vec<char>, Error> {
    let escape = |s: &[char], hyphens: bool| -> Vec<char> {
        let mut out = Vec::with_capacity(s.len());
        for &ch in s {
            if ch == '\\' || (hyphens && ch == '-') {
                out.push('\\');
            }
            out.push(ch);
        }
        out
    };
    if !pat[i..j].contains(&'-') {
        return Ok(escape(&pat[i..j], false));
    }
    let find = |from: usize| (from..j).find(|&k| pat[k] == '-');
    let mut chunks: Vec<Vec<char>> = Vec::new();
    let mut i = i;
    let mut k = if pat[i] == '!' { i + 2 } else { i + 1 };
    while let Some(at) = find(k) {
        chunks.push(pat[i..at].to_vec());
        i = at + 1;
        k = at + 3;
    }
    let chunk = &pat[i.min(j)..j];
    if !chunk.is_empty() {
        chunks.push(chunk.to_vec());
    } else {
        chunks
            .last_mut()
            .ok_or_else(|| Error::raised("IndexError"))?
            .push('-');
    }
    // Remove empty ranges -- invalid in RE.
    for k in (1..chunks.len()).rev() {
        let left = *chunks[k - 1]
            .last()
            .ok_or_else(|| Error::raised("IndexError"))?;
        let right = *chunks[k]
            .first()
            .ok_or_else(|| Error::raised("IndexError"))?;
        if left > right {
            let mut merged = chunks[k - 1][..chunks[k - 1].len() - 1].to_vec();
            merged.extend_from_slice(&chunks[k][1..]);
            chunks[k - 1] = merged;
            chunks.remove(k);
        }
    }
    let mut stuff = Vec::new();
    for (n, chunk) in chunks.iter().enumerate() {
        if n > 0 {
            stuff.push('-');
        }
        stuff.extend(escape(chunk, true));
    }
    Ok(stuff)
}

/// `re`'s parse of the set `[` + `s` + `]` (`re._parser`), where every backslash starts a pair.
fn set(s: &[char]) -> Result<Item, Error> {
    let bad = || Error::raised("PatternError");
    let mut src: Vec<char> = s.to_vec();
    src.push(']');
    let mut pos = 0;
    // One source token: a character, or a backslash and the character it escapes.
    let get = |pos: &mut usize| -> Option<(String, u32)> {
        let c = *src.get(*pos)?;
        *pos += 1;
        if c == '\\' {
            let e = *src.get(*pos)?;
            *pos += 1;
            // Only escapes of punctuation reach here; they stand for the character itself.
            if e.is_ascii_alphanumeric() {
                return None;
            }
            Some((format!("\\{e}"), e as u32))
        } else {
            Some((c.to_string(), c as u32))
        }
    };
    let negate = src[pos] == '^';
    if negate {
        pos += 1;
    }
    let mut members: Vec<(u32, u32)> = Vec::new();
    loop {
        let (this, lo) = get(&mut pos).ok_or_else(bad)?;
        if this == "]" && !members.is_empty() {
            break;
        }
        if src.get(pos) == Some(&'-') {
            pos += 1;
            let (that, hi) = get(&mut pos).ok_or_else(bad)?;
            if that == "]" {
                members.push((lo, lo));
                members.push(('-' as u32, '-' as u32));
                break;
            }
            if hi < lo {
                return Err(bad());
            }
            members.push((lo, hi));
        } else {
            members.push((lo, lo));
        }
    }
    if pos != src.len() {
        return Err(bad());
    }
    Ok(Item::Set { negate, members })
}

/// Match a whole name against translated elements (`re.match(...\z)`).
pub fn matches(name: &[u32], items: &[Item]) -> bool {
    // Greedy matching with backtracking to the last star: exact for single-character elements.
    let (mut n, mut p) = (0, 0);
    let mut star: Option<(usize, usize)> = None;
    while n < name.len() {
        if p < items.len() && items[p] == Item::Star {
            star = Some((p, n));
            p += 1;
        } else if p < items.len() && items[p].accepts(name[n]) {
            n += 1;
            p += 1;
        } else if let Some((sp, sn)) = star {
            p = sp + 1;
            n = sn + 1;
            star = Some((sp, sn + 1));
        } else {
            return false;
        }
    }
    items[p..].iter().all(|i| *i == Item::Star)
}

/// `fnmatch.fnmatchcase(name, pat)`.
pub fn fnmatchcase(name: &str, pat: &str) -> Result<bool, Error> {
    let name: Vec<u32> = name.chars().map(|c| c as u32).collect();
    Ok(matches(&name, &compile(pat)?))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// (name, pattern, fnmatch.fnmatchcase(name, pattern)) recorded from Python 3.14
    /// (`engine-rs/mw-engine/vectors/gen.py`).
    #[test]
    fn matches_python_vectors() {
        let v: serde_json::Value =
            serde_json::from_str(include_str!("../../vectors/fnmatch.json")).unwrap();
        let cases = v.as_array().unwrap();
        assert!(cases.len() > 1000);
        for case in cases {
            let (name, pat) = (case[0].as_str().unwrap(), case[1].as_str().unwrap());
            assert_eq!(
                fnmatchcase(name, pat).unwrap(),
                case[2].as_bool().unwrap(),
                "{name:?} {pat:?}"
            );
        }
    }
}
