//! `engine/credential_text.py`: keep credentials out of what the factory repeats, without guessing
//! which sentence holds one.
//!
//! Near a word such as "password", only ordinary words are shown, those that the project often uses
//! elsewhere, and plain words in a place where a sentence names a thing and no value: "on paper",
//! "in the drawer". A real value is hardly ever one of them. A person still has to keep credentials
//! out of what they write.
//!
//! Positions are counted in characters, as Python counts them. `Ordinary.seen` keeps each text's
//! words themselves where Python keeps `hash(tuple(words))`, which only a hash collision tells apart.

use super::usual_words::usual;
use crate::pylib::casefold::casefold;
use crate::pylib::re::Regex;
use crate::pylib::text;
use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;

pub const MARK: &str = "[\u{2026}]";
pub const NOTE: &str = "A word marked [\u{2026}] may be a credential, so it is not repeated here. It can change the meaning. Read it in the file before you rely on it.";

/// For text in small letters.
const NAMES: &str = concat!(
    r"pass(?:wor[dt]|wd|phrase|code|key)s?|creds?\b|credentials?|secrets?(?![a-z])|(?<!design )(?<!design-)tokens?(?![a-z])|bearer",
    r"|(?:private|api|access|signing|encryption|deploy|ssh|master|licen[cs]e|account|shared|recovery|backup)[ _-]?(?:keys?|codes?)",
    r"|(?:door|gate|lock|padlock|safe|alarm|entry|entrance|garage)[ _-](?:codes?|combinations?)",
    "|kennwort|wachtwoord|contrase\u{f1}a|mot de passe|\\bmdp\\b|\\bsenha|has\u{142}o|l\u{f6}senord|\u{43f}\u{430}\u{440}\u{43e}\u{43b}\\w*",
    "|\u{5bc6}\u{7801}|\u{5bc6}\u{78bc}|\u{30d1}\u{30b9}\u{30ef}\u{30fc}\u{30c9}|\u{be44}\u{bc00}\u{bc88}\u{d638}",
);

static ONLY: LazyLock<Regex> = LazyLock::new(|| Regex::new(NAMES));

/// The first line only skips quickly over letters that no name begins with.
pub static NAME: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&[
        "(?=[_abcdehklmprstw\u{43f}\u{5bc6}\u{30d1}\u{be44}])(?:",
        NAMES,
        r"|secret(?!ar)|(?<!design )(?<!design-)token|_pass\b|\bpass\b(?=\s*[:=|])|(?:\b|_)pwd?\b|\bpins?\b(?=\s*[:=|?]|\s+(?:is|for|code|\d))",
        r#"|\bcombination\b(?=\s*[:=]|\s+(?:is|for)\b)|\blog-?ins?\b\s*[:=|]|\blog(?:ged)? ?in (?:as|with)\b|\bauthorization["']?\s*[:=]|\bwi-?fi\b\s*[:=|]"#,
        r"|\b(?:mysql\w*|psql|sshpass|redis-cli|mongo\w*|docker login)\b.{0,200}\s-\w?[pa]\s*\S|\bcurl\b.{0,200}\s(?:-u|--user)\s*\S)",
    ]
    .concat())
});
static SHAPE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\bwhsec_\w{10}|\bSG\.[\w-]{10}|\bnpm_\w{20}"));
static WORD: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[^\W_]+"));
static PARTS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"(\s+|[=:|,;]+)"));
pub static QUOTED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#""(?:[^"\\\n]|\\.){0,300}"|'(?:[^'\\\n]|\\.){0,300}'|`[^`\n]{0,300}`"#)
});
static ODD: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\w[!$%^&*#?~+@]+\w"));
static RUN: LazyLock<Regex> = LazyLock::new(|| Regex::new("\\[\u{2026}\\](?:\\s+\\[\u{2026}\\])+"));
static TAIL: LazyLock<Regex> =
    LazyLock::new(|| Regex::new("(?i)(?<=\\w)['\u{2019}](?:t|s|d|m|re|ve|ll)\\b"));
static DATE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\W*(?:19|20)\d\d(?:-\d\d){0,2}\W*"));
static DIGIT: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\d"));
static LETTER: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[^\W\d_]"));

/// In so many paragraphs or files of code a project has to use a word before it is shown near the
/// name of a credential.
pub const OFTEN: usize = 5;

/// Well known as passwords. Right after "password:" they are not shown, however usual they are.
const WEAK: &str = "access admin administrator autumn backup computer default demo family green guest hello internet login manager master money network
office operator pass password private public root secret security server service shadow spring summer support system test trust user welcome winter
monday tuesday wednesday thursday friday saturday sunday
january february march april june july august september october november december";
/// Everyday words that may well be a password themselves. Near its name they stay only where they
/// are a place or a time: "on paper", "in the drawer", "every Monday". So "the token window" loses
/// its last word, unless the project often speaks of windows elsewhere.
const EVERYDAY: &str = "april arms august autumn bag bank basement bin board body bridge broker button cabinet camera canary card cards cart cash chain children clients clock
cloud colleague colleagues companion contractor contractors counter cupboard customers december desk disk doctor door dots drawer driver employee
employees engine envelope evening family february fence fight flag flags fleet flight folder folders forge friday friend friends garage gate green
guard guest guests half hallway hand harness heads heartbeat hello home hook hooks interns invoice invoices january journal journey judge july june
keyboard kiosk kitchen laptop laptops lawyer leaf ledger lesson lessons letter light lobby machine machines march midnight million mirror mission
monday money morning mount neighbors neighbours night noon notebook november nurse october orchard orphan paper papers parent parents patient patients
phone phones photo photos picture pilot pocket pool poster printer pupils race reception recipe relatives room rooms roots sandbox saturday scratch
screen seat seed september shadow shelf shell ship shop silicon spring sticker stock stranger strangers street student students summer sunday table
tables teacher teachers thursday ticket tickets track traffic trainees trash tree trees truth tuesday tunnel vault visitor visitors volunteer
volunteers wall wallet warehouse wednesday weight welcome whiteboard window windows winner winter witness yesterday";
const WHERE: &str = "across after around at before behind beside between by during each every in inside near on outside over since under until";
const LEADS: &str = "as for from into of to with";
const VERBS: &str = "is are was were";
const STILL: &str = "a always called currently just now simply still the";
const LINKS: &str = "a all an and at each every for in of on our that the this to your";
const UNITS: &str = "attempts bytes calls characters days digits hours items kb kib letters mb mib milliseconds minutes months ms requests retries rows
seconds times tokens tries users weeks years";
/// These also describe a token: "the token is server side".
const DESCRIBE: &str = "private public security server service system";
/// "Longest password: 128" is a rule and no password.
const MEASURES: &str = "budget cost length lifetime limit limits longest max maximum min minimum per price shortest size";
const DET: &str =
    "a an another any each every her his its my our same that the their these this those your";

static NOT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new("never|not|nobody|neither|nor|cannot|without|no|\\w+n['\u{2019}]t")
});
/// After these, "by", "to" and "with" bring the value, in a ban too: "never change it to visitors".
static SETS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"\b(?:sets?|setting|chang\w+|resets?|replac\w+|switch\w*|updat\w+|turn\w*|log(?:ged)?|sign(?:ed)?|defaults?|swap\w*|exchang\w+|trad\w+|(?:start|begin|end)s?)\b",
    )
});
/// The answer to such a question is the credential itself.
static ASKED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        &[
            r"\b(?:what|which)\b[^.?!]{0,200}?(?:",
            NAMES,
            r"|\bpins?)\s*(?:\?|\b(?:is|are|do|does|did|should|will|can|must|for|on|in|at|to|of)\b)",
        ]
        .concat(),
    )
});

fn has(set: &str, word: &str) -> bool {
    set.split_whitespace().any(|w| w == word)
}

/// `_DET - _WHERE`.
fn det_only(word: &str) -> bool {
    has(DET, word) && !has(WHERE, word)
}

/// The character position of a byte offset.
fn char_at(text: &str, byte: usize) -> usize {
    text[..byte].chars().count()
}

/// `_small(text)`: lower case, except a character whose lower case is longer, so that every
/// position stays where it was.
pub fn small(text: &str) -> String {
    let lowered = text::lower(text);
    if lowered.chars().count() == text.chars().count() {
        return lowered;
    }
    text.chars()
        .map(|c| {
            let l = text::lower(&c.to_string());
            if l.chars().count() == 1 {
                l
            } else {
                c.to_string()
            }
        })
        .collect()
}

/// `places(text)`: where a text names a credential, or holds something that looks like a key or an
/// address with a password in it, as character positions in Python's order.
pub fn places(text: &str) -> Vec<usize> {
    let lowered = small(text);
    let mut out: Vec<usize> = NAME
        .finditer(&lowered)
        .iter()
        .map(|m| char_at(&lowered, m.start()))
        .collect();
    out.extend(values(text));
    out
}

/// `values(text)`: where a text holds something that looks like a credential itself. Its name
/// alone does not count.
pub fn values(text: &str) -> Vec<usize> {
    let mut out = Vec::new();
    for pattern in [&*SHAPE, &*super::intake::KEY, &*super::intake::CREDENTIAL] {
        out.extend(
            pattern
                .finditer(text)
                .iter()
                .map(|m| char_at(text, m.start())),
        );
    }
    // `text.encode("latin-1", errors="replace")`: one byte for each character.
    let bytes: Vec<u8> = text
        .chars()
        .map(|c| u8::try_from(u32::from(c)).unwrap_or(b'?'))
        .collect();
    out.extend(super::delivery_checks::SECRET.starts(&bytes));
    out
}

/// `joined(text)`: the lines of each command in one, and every character where it was.
pub fn joined(text: &str) -> String {
    text.replace("\\\r\n", "   ").replace("\\\n", "  ")
}

/// `near(text)`: whether a text speaks of a credential or seems to hold one, also when a line ends
/// in the middle of its name.
pub fn near(text: &str) -> bool {
    !places(&joined(text).replace('\n', " ")).is_empty()
}

/// `names(text)`: the words in a text that name a credential, and nothing around them, sorted.
pub fn names(text: &str) -> Vec<String> {
    let flat = small(text).replace('\n', " ");
    let mut found: Vec<String> = ONLY
        .finditer(&flat)
        .iter()
        .map(|m| m.as_str().to_string())
        .collect();
    found.sort();
    found.dedup();
    found
}

/// `words(text)`: `[^\W_]+` of the case-folded text.
pub fn words(text: &str) -> Vec<String> {
    let folded = casefold(text);
    WORD.finditer(&folded)
        .iter()
        .map(|m| m.as_str().to_string())
        .collect()
}

fn find_word_from(text: &str, char_pos: usize) -> bool {
    // `_WORD.search(text, pos)`: a word at or after a character position.
    let byte = text
        .char_indices()
        .nth(char_pos)
        .map_or(text.len(), |(b, _)| b);
    text[byte..].chars().any(|c| text::is_word(c) && c != '_')
}

/// `_strange(part)`: whether letters and digits or signs are mixed as in a value that a machine
/// made up.
fn strange(part: &str) -> bool {
    part.chars().count() > 7
        && (DIGIT.is_match(part) && LETTER.is_match(part) || ODD.is_match(part))
}

/// `Ordinary`: the words that are in usual use, in English or often enough in a project, where no
/// credential is near.
#[derive(Default, Debug, Clone)]
pub struct Ordinary {
    used: HashMap<String, usize>,
    seen: HashSet<Vec<String>>,
}

impl Ordinary {
    pub fn new() -> Ordinary {
        Ordinary::default()
    }

    /// `used[word]`.
    pub fn used(&self, word: &str) -> usize {
        self.used.get(word).copied().unwrap_or(0)
    }

    /// `add(text)`: count the words of one place. The same text in five places is a copy, and makes
    /// none of its words usual.
    pub fn add(&mut self, text: &str) {
        let found = words(text);
        if self.seen.insert(found.clone()) {
            let distinct: HashSet<String> = found.into_iter().collect();
            for word in distinct {
                *self.used.entry(word).or_default() += 1;
            }
        }
    }

    /// `_plain(part, after, also)`: whether every word in the part is in usual use.
    fn plain(&self, part: &str, after: &str, also: &[String]) -> bool {
        let found = words(&TAIL.remove(part));
        if found.len() > 1 && ODD.is_match(part) {
            return false;
        }
        if DATE.fullmatch(part).is_some()
            || found.len() == 1
                && text::isdecimal(&found[0])
                && (found[0].chars().count() < 4 || has(UNITS, after))
        {
            return true;
        }
        for word in &found {
            let n = word.chars().count();
            let short = found.len() == 1 && n < 4 && text::isalpha(word);
            let stem = word.strip_suffix('s');
            let ok = short
                || usual(word)
                || stem.is_some_and(usual)
                || usual(&format!("{word}s"))
                || also.iter().any(|a| a == word)
                || self.used(word) >= OFTEN
                || ONLY.fullmatch(word).is_some()
                || ["pass", "key", "keys", "pin"].contains(&word.as_str());
            if !ok {
                return false;
            }
        }
        true
    }

    /// `_value(part, weak, short)`: whether a part right after "password:" may be the password.
    /// More is asked of a word there.
    fn value(&self, part: &str, weak: bool, short: usize) -> bool {
        words(part)
            .iter()
            .filter(|w| w.chars().count() >= short || !text::isalpha(w))
            .any(|w| {
                weak && has(WEAK, w)
                    || short == 0 && has(EVERYDAY, w)
                    || !usual(w) && !(text::isdecimal(w) && w.chars().count() < 3)
            })
    }

    /// `hide(text, also, only_value, title)`: the text without what may be a credential. `None`
    /// when too much of it would be missing to understand it.
    ///
    /// `also` holds words that are known to be harmless. `only_value` hides what follows
    /// "password:" or looks like a key.
    pub fn hide(
        &self,
        text: &str,
        also: &[String],
        only_value: bool,
        title: bool,
    ) -> Option<String> {
        let parts = split_parts(text);
        let title = title && !NAME.is_match(text);
        let mut out: Vec<String> = Vec::with_capacity(parts.len());
        let (mut named, mut told, mut linked) = (false, false, false);
        let mut before = String::new();
        let (mut shown, mut hidden) = (0usize, 0usize);
        let (mut measured, mut gauge, mut answer, mut gone, mut fresh, mut listed) =
            (false, false, false, false, false, false);
        let mut said = String::new();
        let mut place = false;
        let strip_low = ".,!?()*_`\"'";
        for (at, part) in parts.iter().enumerate() {
            let part = part.as_str();
            if at % 2 == 1 {
                let was_told = told;
                told = was_told || named && !is_space(part);
                listed = listed || gone && part.contains(',');
                out.push(part.to_string());
                continue;
            }
            if part.is_empty() {
                continue;
            }
            let low = text::strip_chars(&small(part), strip_low).to_string();
            let after = if at + 2 < parts.len() {
                text::strip_chars(&small(&parts[at + 2]), ".,!?()").to_string()
            } else {
                String::new()
            };
            let verb = named && has(VERBS, &low);
            let digits = text::isdecimal(&low.replace('.', ""));
            let counted = digits && (measured || has(UNITS, &after));
            let number = named && digits && low.chars().count() > 3 && !counted;
            let colon = at + 1 < parts.len() && parts[at + 1].starts_with(':');
            answer = answer && !(colon && (low == "why" || low == "from"));
            let slash = gone && low == "/";
            let last = part.chars().last().unwrap_or_default();
            let ends = !only_value
                || !has(DESCRIBE, &low)
                || words(&after).is_empty()
                || ".,;!?".contains(last)
                || !is_space(&parts[at + 1]);
            let value = !counted
                && (told && self.value(part, ends, 0)
                    || (listed || answer) && !colon && self.value(part, ends, 4));
            let keep = if verb || slash || told && has(STILL, &low) {
                true
            } else if only_value {
                !(value
                    || number
                    || near(part) && names(part).is_empty()
                    || strange(part) && !self.plain(part, "", also))
            } else {
                let mut keep = counted || !(value || number) && self.plain(part, &after, also);
                if keep
                    && has(EVERYDAY, &low)
                    && !title
                    && (has(WEAK, &low) || self.used(&low) < OFTEN)
                {
                    place = !fresh && self.place(&low, &parts, at, &said, place);
                    keep = place;
                }
                keep
            };
            out.push(if keep {
                part.to_string()
            } else {
                MARK.to_string()
            });
            if keep {
                shown += 1;
            } else {
                hidden += 1;
            }
            told = verb || slash || told && has(STILL, &low);
            gone = !keep;
            listed = false;
            fresh = gone || fresh && has(DET, &low);
            said = last_chars(&format!("{said} {}", small(part)), 300);
            if part.ends_with('?') {
                answer = ASKED.is_match(&said);
            }
            if part.ends_with(['.', '!', '?']) {
                said.clear();
            }
            // A "token lifetime" is no token, so the name has to come last.
            let both = small(&format!("{before} {part}="));
            let start = before.chars().count() + 1;
            let is_name = NAME.finditer(&both).iter().any(|m| {
                let end = char_at(&both, m.end());
                end > start && !find_word_from(&both, end)
            });
            linked = !is_name && named && (linked || has(LINKS, &low) || part.starts_with('('));
            // Only a measure right before the name says that a number after it is a limit.
            measured = if is_name {
                gauge
            } else {
                measured && !".;!?".contains(last)
            };
            gauge = words(part).iter().any(|w| has(MEASURES, w)) || gauge && has(LINKS, &low);
            named = is_name || linked && keep && !part.ends_with(['.', '!', '?']);
            before = part.to_string();
        }
        if hidden * 3 > shown + hidden && !only_value {
            return None;
        }
        Some(sub_runs(&out.concat()))
    }

    /// `_place(low, parts, at, said, kept)`: whether an everyday word names a place, a time or
    /// people who may not know: "on a borrowed laptop", "never give it to visitors".
    fn place(&self, low: &str, parts: &[String], at: usize, said: &str, kept: bool) -> bool {
        let named = |text: &str| {
            let t = format!("{text}=");
            NAME.finditer(&t)
                .iter()
                .any(|m| !find_word_from(&t, char_at(&t, m.end())))
        };
        let mut back: Vec<String> = parts[at.saturating_sub(10)..at]
            .iter()
            .step_by(2)
            .filter(|p| !p.is_empty())
            .map(|p| text::strip_chars(&small(p), "()*_`\"'").to_string())
            .collect();
        let Some(last) = back.last() else {
            return false;
        };
        // `back[-1][-1:] in ".,!?"`: an empty word counts, as "" is in every string.
        let ends = last.chars().last().is_none_or(|c| ".,!?".contains(c));
        if !is_space(&parts[at - 1]) || parts[at - 2].is_empty() || ends {
            return false;
        }
        if at + 2 < parts.len()
            && is_space(&parts[at + 1])
            && low == small(&parts[at])
            && named(&format!(
                "{low} {}",
                text::strip_chars(&small(&parts[at + 2]), ".,!?")
            ))
        {
            // "The door PIN" says whose it is.
            return !named(&back[back.len() - 1]);
        }
        if ["and", "or", "nor"].contains(&back[back.len() - 1].as_str()) {
            return kept;
        }
        while back.len() > 1 && det_only(&back[back.len() - 1]) {
            back.pop();
        }
        let lead_like = |w: &str| has(WHERE, w) || has(LEADS, w);
        if back.len() > 2
            && !lead_like(&back[back.len() - 1])
            && (has(DET, &back[back.len() - 2]) || lead_like(&back[back.len() - 2]))
        {
            // "on a borrowed laptop"
            back.pop();
            while back.len() > 1 && det_only(&back[back.len() - 1]) {
                back.pop();
            }
        }
        let lead = back[back.len() - 1].as_str();
        let sets = SETS.is_match(said);
        if lead == "for" || lead == "of" {
            let from = back.len().saturating_sub(3);
            let to = back.len() - 1;
            return !sets && named(&back[from.min(to)..to].join(" "));
        }
        if lead == "to" || lead == "with" {
            return low.ends_with('s') && NOT.is_match(said) && !sets;
        }
        has(WHERE, lead) && !(lead == "by" && sets)
    }
}

/// `str.isspace()`.
fn is_space(s: &str) -> bool {
    !s.is_empty() && s.chars().all(text::is_space)
}

/// `s[-n:]` in characters.
fn last_chars(s: &str, n: usize) -> String {
    let count = s.chars().count();
    s.chars().skip(count.saturating_sub(n)).collect()
}

/// `_PARTS.split(text)`: the text between separators, and each separator, in turn.
fn split_parts(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut last = 0;
    for m in PARTS.finditer(text) {
        out.push(text[last..m.start()].to_string());
        out.push(m.as_str().to_string());
        last = m.end();
    }
    out.push(text[last..].to_string());
    out
}

/// `_RUN.sub(MARK, text)`.
fn sub_runs(text: &str) -> String {
    let mut out = String::new();
    let mut last = 0;
    for m in RUN.finditer(text) {
        out.push_str(&text[last..m.start()]);
        out.push_str(MARK);
        last = m.end();
    }
    out.push_str(&text[last..]);
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ops::twin::{root, run_python};
    use serde_json::{Value, json};

    #[test]
    fn patterns_build() {
        for re in [
            &*ONLY, &*NAME, &*SHAPE, &*WORD, &*PARTS, &*QUOTED, &*ODD, &*RUN, &*TAIL, &*DATE,
            &*NOT, &*SETS, &*ASKED,
        ] {
            let _ = re.is_match("");
        }
    }

    /// Texts that name, hold or only mention a credential, in several languages and shapes.
    fn crafted() -> Vec<String> {
        let key = concat!("gh", "p_", "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5");
        let live = concat!("sk", "_live_", "0123456789abcdef");
        [
            "password: hunter2",
            "The password is on paper in the drawer.",
            "Never give the PIN to visitors.",
            "Never change it to visitors, the pin is 4711.",
            "token lifetime: 3600 seconds",
            "Longest password: 128",
            "mysql -u root -pS3cretValue shop",
            "curl -u admin:pw https://example.test/api", // gitleaks:allow (made-up test input)
            "What is the wifi password? It is swordfish.",
            "What is the wi-fi: guest123",
            "The door code is 4711 and the gate code is 0000.",
            "the token is server side",
            "log in as admin with Password123!",
            "passwords: summer, winter, autumn",
            "Don't share the key with strangers.",
            "Set the password to visitors",
            "The admin password for the staging laptop is on a sticker under the desk.",
            "Password: correct horse battery staple",
            "Use the recovery code from the envelope in the safe",
            "secret = \"x9Fq2!Lp#\"",
            "Passwort: Sommer2024",
            "Пароль: тест123",
            "パスワード: abc123",
            "비밀번호 1234",
            "mot de passe: soleil",
            "İstanbul password Kılıç",
            "ǅemal token ĸ",
            "design token colors",
            "design-tokens are in figma",
            "The combination is 12-34-56 for the padlock.",
            "authorization: Bearer abcdef123456",
            "login: root",
            "backup codes, printed, in the kitchen drawer",
            "sshpass -p hunter2 ssh host",
            "docker login -p s3cr3t registry",
            "Account key ROTATED every Monday at noon",
            "the signing key lives in the vault; ask the lawyer",
            "export API_KEY=abc\\\n  --more stuff",
            "password \\\r\n value",
            "2024-01-02 password reset",
            "PIN for the bank card: 9921",
            "Which token should I use? The blue one.",
            "The token window closes at midnight.",
            "the password is the same as the wifi password",
            "a secretary is not a secret",
            "pass: x",
            "our pwd is weird",
            "_pass = open sesame",
            "licence key XXXX-YYYY-ZZZZ",
            key,
            live,
            "",
            "   ",
            "password",
            "token: ",
            "The token (a long one) is in 1Password.",
            "access codes for the door: see the whiteboard",
            "Nobody knows the password to the fridge.",
            "The credentials, the tokens and the keys stay with the guard.",
        ]
        .iter()
        .map(|s| s.to_string())
        .collect()
    }

    fn corpus() -> (Vec<String>, Vec<String>) {
        let root = root();
        let mut texts = crafted();
        let mut usual = Vec::new();
        let mut files: Vec<_> = ["README.md", "AGENTS.md", "SECURITY.md", "CONTRIBUTING.md"]
            .iter()
            .map(|f| root.join(f))
            .collect();
        if let Ok(dir) = std::fs::read_dir(root.join("docs")) {
            let mut more: Vec<_> = dir
                .filter_map(|e| e.ok().map(|e| e.path()))
                .filter(|p| p.extension().is_some_and(|x| x == "md"))
                .collect();
            more.sort();
            files.extend(more);
        }
        for f in files {
            let Ok(body) = std::fs::read_to_string(&f) else {
                continue;
            };
            for (n, line) in body.lines().enumerate() {
                if line.trim().is_empty() {
                    continue;
                }
                if n % 3 == 0 {
                    usual.push(line.to_string());
                }
                if near(line) || n % 7 == 0 {
                    texts.push(line.to_string());
                }
            }
        }
        (texts, usual)
    }

    #[test]
    fn matches_python() {
        let (texts, usual) = corpus();
        let script = "import json, sys\nsys.path.insert(0, 'engine')\nimport credential_text as ct\n\
             d = json.load(sys.stdin)\no = ct.Ordinary(d['usual'])\n\
             for t in d['texts']:\n    print(json.dumps(dict(places=sorted(ct.places(t)), near=ct.near(t), \
             names=ct.names(t), words=ct.words(t), joined=ct.joined(t), hide=o.hide(t), \
             value=o.hide(t, only_value=True), title=o.hide(t, title=True), \
             also=o.hide(t, also=('zebra', 'drawer')))))\n";
        let input = json!({"texts": texts, "usual": usual}).to_string();
        let out = run_python(&["-c", script], input.as_bytes(), &root());
        let expected: Vec<Value> = String::from_utf8(out)
            .expect("utf-8")
            .lines()
            .map(|l| serde_json::from_str(l).expect("json"))
            .collect();
        assert_eq!(expected.len(), texts.len(), "python output");
        let mut o = Ordinary::new();
        for u in &usual {
            o.add(u);
        }
        let also = ["zebra".to_string(), "drawer".to_string()];
        let mut differ = Vec::new();
        for (t, want) in texts.iter().zip(&expected) {
            let mut places = places(t);
            places.sort();
            let got = json!({
                "places": places, "near": near(t), "names": names(t), "words": words(t),
                "joined": joined(t), "hide": o.hide(t, &[], false, false),
                "value": o.hide(t, &[], true, false), "title": o.hide(t, &[], false, true),
                "also": o.hide(t, &also, false, false),
            });
            if &got != want {
                differ.push(format!("{t:?}\n  python {want}\n  rust   {got}"));
            }
        }
        assert!(
            differ.is_empty(),
            "{} of {} texts differ:\n{}",
            differ.len(),
            texts.len(),
            differ
                .iter()
                .take(15)
                .cloned()
                .collect::<Vec<_>>()
                .join("\n")
        );
        assert!(texts.len() > 200, "{} texts", texts.len());
    }
}
