//! The part of Python's `argparse` (3.14) that the CLI helpers ported from `scripts/` use:
//! positional arguments that take one value each, options that take one value, `store_true` flags, `type=int`, the implicit
//! `-h/--help`, `allow_abbrev=False`, and a `Parser.error` that raises instead of printing. Parsing
//! follows `ArgumentParser._parse_known_args` step by step, so the same command lines succeed, fail
//! or print help. Help is laid out as `HelpFormatter` lays it out, without the colours Python adds
//! on a terminal.

use mw_engine::pylib::text;
use std::collections::HashMap;

#[derive(Clone, Copy, PartialEq)]
pub enum Kind {
    /// One string.
    Text,
    /// One value read with Python's `int()`.
    Int,
    /// `action="store_true"`.
    Flag,
}

pub struct Arg {
    pub dest: &'static str,
    /// Empty for the positional argument.
    pub flag: &'static str,
    pub metavar: &'static str,
    pub kind: Kind,
    pub required: bool,
    pub help: &'static str,
}

#[derive(Clone, Debug, PartialEq)]
pub enum Val {
    Text(String),
    /// Python's unbounded int, saturated at the i128 bounds (only range checks follow).
    Int(i128),
    Flag(bool),
}

pub struct Parser {
    pub prog: &'static str,
    pub description: &'static str,
    pub args: Vec<Arg>,
    /// `add_mutually_exclusive_group()`s that are not required, by the options' `dest`.
    pub exclusive: &'static [&'static [&'static str]],
}

pub enum Parsed {
    /// `-h` or `--help`: print this and exit 0.
    Help(String),
    Values(HashMap<&'static str, Val>),
}

/// `Parser.error`: every usage error is one ValueError to the caller.
#[derive(Debug)]
pub struct Invalid;

impl Parsed {
    pub fn text(v: &HashMap<&'static str, Val>, dest: &str) -> Option<String> {
        match v.get(dest) {
            Some(Val::Text(s)) => Some(s.clone()),
            _ => None,
        }
    }
    pub fn int(v: &HashMap<&'static str, Val>, dest: &str) -> Option<i128> {
        match v.get(dest) {
            Some(Val::Int(n)) => Some(*n),
            _ => None,
        }
    }
    pub fn flag(v: &HashMap<&'static str, Val>, dest: &str) -> bool {
        matches!(v.get(dest), Some(Val::Flag(true)))
    }
}

/// Python's `int(text)` in base 10: Unicode spaces and decimal digits, a sign, underscores between
/// digits, and at most 4300 digits. `None` where Python raises ValueError.
pub fn py_int(s: &str) -> Option<i128> {
    let mut ascii = String::with_capacity(s.len());
    for ch in s.chars() {
        if (ch as u32) < 127 {
            ascii.push(ch);
        } else if text::is_space(ch) {
            ascii.push(' ');
        } else {
            ascii.push(char::from(b'0' + text::digit(ch)? as u8));
        }
    }
    let t = ascii.trim_matches(|c| " \t\n\x0b\x0c\r".contains(c));
    let (negative, body) = match t.as_bytes().first() {
        Some(b'-') => (true, &t[1..]),
        Some(b'+') => (false, &t[1..]),
        _ => (false, t),
    };
    let b = body.as_bytes();
    if b.is_empty() || !b[0].is_ascii_digit() || !b[b.len() - 1].is_ascii_digit() {
        return None;
    }
    let mut value: i128 = 0;
    let mut digits = 0;
    let mut prev_underscore = false;
    for &c in b {
        if c == b'_' {
            if prev_underscore {
                return None;
            }
            prev_underscore = true;
            continue;
        }
        if !c.is_ascii_digit() {
            return None;
        }
        prev_underscore = false;
        digits += 1;
        value = value
            .saturating_mul(10)
            .saturating_add(i128::from(c - b'0'));
    }
    if digits > 4300 {
        return None;
    }
    Some(if negative { -value } else { value })
}

impl Parser {
    fn option(&self, s: &str) -> Option<usize> {
        if s == "-h" || s == "--help" {
            return Some(usize::MAX);
        }
        self.args
            .iter()
            .position(|a| !a.flag.is_empty() && a.flag == s)
    }

    /// `_parse_optional`: `None` for a positional string, else (action, explicit argument, sep).
    /// The action is `None` for an unknown option and `usize::MAX` for help.
    #[allow(clippy::type_complexity)]
    fn optional(&self, s: &str) -> Option<(Option<usize>, Option<String>, Option<&'static str>)> {
        if s.is_empty() || !s.starts_with('-') {
            return None;
        }
        if let Some(i) = self.option(s) {
            return Some((Some(i), None, None));
        }
        if s.chars().count() == 1 {
            return None;
        }
        if let Some((name, value)) = s.split_once('=')
            && let Some(i) = self.option(name)
        {
            return Some((Some(i), Some(value.to_string()), Some("=")));
        }
        // `_get_option_tuples`: without abbreviations only `-h` can start a longer single-dash string.
        if !s.starts_with("--") && s.starts_with("-h") {
            return Some((Some(usize::MAX), Some(s[2..].to_string()), Some("")));
        }
        // `_negative_number_matcher` (`-\.?\d`), with no negative-number-like options.
        let b = s.as_bytes();
        let digit_at = |i: usize| {
            s[i..]
                .chars()
                .next()
                .is_some_and(|c| text::digit(c).is_some())
        };
        if b.len() > 1 && (digit_at(1) || (b[1] == b'.' && b.len() > 2 && digit_at(2))) {
            return None;
        }
        if s.contains(' ') {
            return None;
        }
        Some((None, None, None))
    }

    pub fn parse(&self, argv: &[String]) -> Result<Parsed, Invalid> {
        match self.parse_known(argv)? {
            (parsed, 0) => Ok(parsed),
            _ => Err(Invalid),
        }
    }

    /// `take_action`'s "not allowed with argument": another option of `dest`'s exclusive group
    /// was already taken. Python raises as the second one is taken, so before a later `-h`.
    fn conflict(&self, dest: &str, seen: &[usize]) -> bool {
        self.exclusive.iter().any(|group| {
            group.contains(&dest)
                && seen.iter().any(|&i| {
                    let other = self.args[i].dest;
                    other != dest && group.contains(&other)
                })
        })
    }

    /// `parse_known_args`: the values and how many strings were not recognized (a subparser hands
    /// those back, and the top-level parser reports them with its own usage).
    pub fn parse_known(&self, argv: &[String]) -> Result<(Parsed, usize), Invalid> {
        // The pattern of `_parse_known_args`: O for an option, A for an argument, - for the first `--`.
        let mut pattern = Vec::new();
        let mut options = HashMap::new();
        let mut rest = false;
        for (i, s) in argv.iter().enumerate() {
            if rest {
                pattern.push(b'A');
            } else if s == "--" {
                pattern.push(b'-');
                rest = true;
            } else if let Some(o) = self.optional(s) {
                options.insert(i, o);
                pattern.push(b'O');
            } else {
                pattern.push(b'A');
            }
        }
        let mut values: HashMap<&'static str, Val> = HashMap::new();
        let mut seen: Vec<usize> = Vec::new();
        let mut extras = 0usize;
        // The positionals not yet matched, in order.
        let mut positional: Vec<usize> = (0..self.args.len())
            .filter(|&i| self.args[i].flag.is_empty())
            .rev()
            .collect();
        let max = options.keys().max().copied();
        let mut start = 0usize;

        // `consume_positionals`: each remaining positional in turn matches `-*A-*` (the greedy
        // `_match_arguments_partial`), as many as match before the next option.
        let consume_positionals = |mut start: usize,
                                   positional: &mut Vec<usize>,
                                   values: &mut HashMap<&'static str, Val>,
                                   seen: &mut Vec<usize>|
         -> usize {
            while let Some(&p) = positional.last() {
                let mut end = start;
                while end < pattern.len() && pattern[end] == b'-' {
                    end += 1;
                }
                if end >= pattern.len() || pattern[end] != b'A' {
                    break;
                }
                end += 1;
                while end < pattern.len() && pattern[end] == b'-' {
                    end += 1;
                }
                let mut args: Vec<&String> = argv[start..end].iter().collect();
                if pattern[start..end].contains(&b'-')
                    && let Some(i) = args.iter().position(|s| s.as_str() == "--")
                {
                    args.remove(i);
                }
                values.insert(self.args[p].dest, Val::Text(args[0].clone()));
                seen.push(p);
                positional.pop();
                start = end;
            }
            start
        };

        if let Some(max) = max {
            while start <= max {
                let next = *options.keys().filter(|&&i| i >= start).min().unwrap();
                if start != next {
                    let end = consume_positionals(start, &mut positional, &mut values, &mut seen);
                    if end > start {
                        start = end;
                        continue;
                    }
                }
                if !options.contains_key(&start) {
                    extras += next - start;
                    start = next;
                }
                // `consume_optional`.
                let (action, explicit, sep) = options[&start].clone();
                let Some(mut action) = action else {
                    extras += 1;
                    start += 1;
                    continue;
                };
                let mut explicit = explicit;
                let mut sep = sep;
                let mut taken: Vec<(usize, Option<String>)> = Vec::new();
                let stop;
                loop {
                    let takes = action != usize::MAX && self.args[action].kind != Kind::Flag;
                    if let Some(x) = explicit.clone() {
                        if takes {
                            taken.push((action, Some(x)));
                            stop = start + 1;
                            break;
                        }
                        // Only `-h` followed by more characters reaches here with `sep == ""`.
                        if sep != Some("") || x.is_empty() || x.starts_with('-') {
                            return Err(Invalid);
                        }
                        taken.push((action, None));
                        let Some(tail) = x.strip_prefix('h') else {
                            extras += 1;
                            stop = start + 1;
                            break;
                        };
                        action = usize::MAX;
                        if tail.is_empty() {
                            explicit = None;
                            sep = None;
                        } else if let Some(v) = tail.strip_prefix('=') {
                            explicit = Some(v.to_string());
                            sep = Some("=");
                        } else {
                            explicit = Some(tail.to_string());
                            sep = Some("");
                        }
                        continue;
                    }
                    if takes {
                        if start + 1 < pattern.len() && pattern[start + 1] == b'A' {
                            taken.push((action, Some(argv[start + 1].clone())));
                            stop = start + 2;
                        } else {
                            return Err(Invalid);
                        }
                    } else {
                        taken.push((action, None));
                        stop = start + 1;
                    }
                    break;
                }
                for (action, value) in taken {
                    if action == usize::MAX {
                        return Ok((Parsed::Help(self.help()), 0));
                    }
                    let a = &self.args[action];
                    let v = match a.kind {
                        Kind::Flag => Val::Flag(true),
                        Kind::Text => Val::Text(value.unwrap()),
                        Kind::Int => Val::Int(py_int(&value.unwrap()).ok_or(Invalid)?),
                    };
                    if self.conflict(a.dest, &seen) {
                        return Err(Invalid);
                    }
                    values.insert(a.dest, v);
                    seen.push(action);
                }
                start = stop;
            }
        }
        let stop = consume_positionals(start, &mut positional, &mut values, &mut seen);
        extras += argv.len() - stop;
        if self
            .args
            .iter()
            .enumerate()
            .any(|(i, a)| a.required && !seen.contains(&i))
        {
            return Err(Invalid);
        }
        for a in &self.args {
            if a.kind == Kind::Flag {
                values.entry(a.dest).or_insert(Val::Flag(false));
            }
        }
        Ok((Parsed::Values(values), extras))
    }

    fn invocation(a: &Arg) -> String {
        match (a.flag.is_empty(), a.kind) {
            (true, _) => a.metavar.to_string(),
            (false, Kind::Flag) => a.flag.to_string(),
            _ => format!("{} {}", a.flag, a.metavar),
        }
    }

    /// `format_help()` at the width `shutil.get_terminal_size()` gives, as Python prints it
    /// without colour.
    pub fn help(&self) -> String {
        self.help_at(terminal_columns() - 2)
    }

    pub fn help_at(&self, width: i64) -> String {
        let max_help_position = 24.min((width - 20).max(4));
        let help = ("-h, --help", "show this help message and exit");
        let mut widest = help.0.len() as i64 + 2;
        for a in &self.args {
            widest = widest.max(Self::invocation(a).chars().count() as i64 + 2);
        }
        let mut out = String::new();
        // Usage.
        let prefix = "usage: ";
        let mut opt_parts = vec!["[-h]".to_string()];
        let mut pos_parts = Vec::new();
        let mut grouped: Vec<usize> = Vec::new();
        for a in &self.args {
            if a.flag.is_empty() {
                pos_parts.push(a.metavar.to_string());
                continue;
            }
            // `_get_actions_usage_parts`: a group's options go where its first one is, as
            // `[a |`, `b |`, ... `z]`, each without its own brackets.
            let group = self.exclusive.iter().position(|g| g.contains(&a.dest));
            if let Some(g) = group {
                if grouped.contains(&g) {
                    continue;
                }
                grouped.push(g);
                let members: Vec<&Arg> = std::iter::once(a)
                    .chain(self.exclusive[g].iter().filter_map(|d| {
                        self.args
                            .iter()
                            .find(|x| x.dest == *d && x.dest != a.dest && !x.flag.is_empty())
                    }))
                    .collect();
                if members.len() > 1 {
                    let last = members.len() - 1;
                    for (i, m) in members.iter().enumerate() {
                        let mut part = Self::invocation(m);
                        if i == 0 {
                            part = format!("[{part}");
                        }
                        part.push_str(if i == last { "]" } else { " |" });
                        opt_parts.push(part);
                    }
                    continue;
                }
            }
            let inner = Self::invocation(a);
            opt_parts.push(if a.required {
                inner
            } else {
                format!("[{inner}]")
            });
        }
        let prog = self.prog.to_string();
        let all: Vec<String> = std::iter::once(prog.clone())
            .chain(opt_parts.iter().cloned())
            .chain(pos_parts.iter().cloned())
            .collect();
        let usage = all.join(" ");
        let text_width = width;
        let len = |s: &str| s.chars().count() as i64;
        let usage = if len(prefix) + len(&usage) > text_width {
            let get_lines = |parts: &[String], indent: &str, prefix: Option<&str>| -> Vec<String> {
                let mut lines = Vec::new();
                let mut line: Vec<String> = Vec::new();
                let indent_length = len(indent);
                let mut line_len = match prefix {
                    Some(p) => len(p) - 1,
                    None => indent_length - 1,
                };
                for part in parts {
                    if line_len + 1 + len(part) > text_width && !line.is_empty() {
                        lines.push(format!("{indent}{}", line.join(" ")));
                        line.clear();
                        line_len = indent_length - 1;
                    }
                    line.push(part.clone());
                    line_len += len(part) + 1;
                }
                if !line.is_empty() {
                    lines.push(format!("{indent}{}", line.join(" ")));
                }
                if prefix.is_some() && !lines.is_empty() {
                    lines[0] = lines[0].chars().skip(indent_length as usize).collect();
                }
                lines
            };
            let lines = if (len(prefix) + len(&prog)) as f64 <= 0.75 * text_width as f64 {
                let indent = " ".repeat((len(prefix) + len(&prog) + 1) as usize);
                let mut first = vec![prog.clone()];
                first.extend(opt_parts.iter().cloned());
                let mut lines = get_lines(&first, &indent, Some(prefix));
                lines.extend(get_lines(&pos_parts, &indent, None));
                lines
            } else {
                let indent = " ".repeat(len(prefix) as usize);
                let mut parts = opt_parts.clone();
                parts.extend(pos_parts.iter().cloned());
                let mut lines = get_lines(&parts, &indent, None);
                if lines.len() > 1 {
                    lines = get_lines(&opt_parts, &indent, None);
                    lines.extend(get_lines(&pos_parts, &indent, None));
                }
                let mut with = vec![prog.clone()];
                with.extend(lines);
                with
            };
            lines.join("\n")
        } else {
            usage
        };
        out.push_str(&format!("{prefix}{usage}\n\n"));
        // Description: a section only when there is one.
        let text_width = (width).max(11);
        if !self.description.is_empty() {
            for line in wrap(self.description, text_width) {
                out.push_str(&line);
                out.push('\n');
            }
            out.push('\n');
        }
        let help_position = (widest + 2).min(max_help_position);
        let help_width = (width - help_position).max(11);
        let action = |out: &mut String, invocation: &str, help: &str| {
            let action_width = help_position - 2 - 2;
            if help.is_empty() {
                out.push_str(&format!("  {invocation}\n"));
                return;
            }
            let indent_first = if len(invocation) <= action_width {
                out.push_str(&format!("  {invocation:<w$}  ", w = action_width as usize));
                0
            } else {
                out.push_str(&format!("  {invocation}\n"));
                help_position
            };
            let lines = wrap(help, help_width);
            out.push_str(&format!(
                "{}{}\n",
                " ".repeat(indent_first as usize),
                lines[0]
            ));
            for l in &lines[1..] {
                out.push_str(&format!("{}{l}\n", " ".repeat(help_position as usize)));
            }
        };
        // `format_help` leaves out a group with no arguments.
        if self.args.iter().any(|a| a.flag.is_empty()) {
            out.push_str("positional arguments:\n");
            for a in self.args.iter().filter(|a| a.flag.is_empty()) {
                action(&mut out, &Self::invocation(a), a.help);
            }
            out.push('\n');
        }
        out.push_str("options:\n");
        action(&mut out, help.0, help.1);
        for a in self.args.iter().filter(|a| !a.flag.is_empty()) {
            action(&mut out, &Self::invocation(a), a.help);
        }
        out
    }
}

/// `shutil.get_terminal_size().columns`: `COLUMNS` when a positive integer, else the terminal on
/// standard output, else 80.
fn terminal_columns() -> i64 {
    if let Ok(c) = std::env::var("COLUMNS")
        && let Some(n) = py_int(&c)
        && n > 0
    {
        return n.min(i128::from(i64::MAX / 2)) as i64;
    }
    let mut size: libc::winsize = unsafe { std::mem::zeroed() };
    // SAFETY: TIOCGWINSZ fills `size` for a terminal and fails otherwise.
    if unsafe { libc::ioctl(1, libc::TIOCGWINSZ, &mut size) } == 0 && size.ws_col > 0 {
        return i64::from(size.ws_col);
    }
    80
}

/// `textwrap.wrap(text, width)` after argparse's whitespace normalisation, for text without
/// hyphenated words: greedy filling, and words longer than a line broken at its width.
fn wrap(text: &str, width: i64) -> Vec<String> {
    let width = width.max(1) as usize;
    let mut chunks: Vec<String> = text.split_ascii_whitespace().map(str::to_string).collect();
    chunks.reverse();
    let mut lines = Vec::new();
    while !chunks.is_empty() {
        let mut line: Vec<String> = Vec::new();
        let mut used = 0usize;
        while let Some(chunk) = chunks.last() {
            let n = chunk.chars().count();
            let gap = usize::from(!line.is_empty());
            if used + gap + n <= width {
                used += gap + n;
                line.push(chunks.pop().unwrap());
            } else {
                break;
            }
        }
        let mut text = line.join(" ");
        // `_handle_long_word`: the rest of this line, after the space that followed its last word.
        // The space after the last word stays on the line only if it fitted there.
        if let Some(chunk) = chunks.pop_if(|c| c.chars().count() > width) {
            let gap = usize::from(!line.is_empty() && used < width);
            let space = width - used - gap;
            let head: String = chunk.chars().take(space).collect();
            let tail: String = chunk.chars().skip(space).collect();
            if gap == 1 {
                text.push(' ');
            }
            text.push_str(&head);
            chunks.push(tail);
        }
        if !text.is_empty() {
            lines.push(text);
        }
    }
    lines
}
