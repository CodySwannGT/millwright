//! `engine/guardrail_questions.py`: the needs worth asking about. Areas are fixed and few.
//! Questions inside an area are open. Helper-only data: `guardrail_answers`, `guardrails` and
//! `readiness` read it.
//!
//! A question names a mistake that could get through, never a tool to install. The techniques are
//! examples for an agent new to the subject. They are not requirements, a ranking or an exhaustive
//! list, and no answer is inferred from them.

/// One question inside an area: its key, the question and example techniques.
pub type Item = (&'static str, &'static str, &'static [&'static str]);

/// `AREAS`, in Python's order: area, its question, and its questions by key.
pub const AREAS: &[(&str, &str, &[Item])] = &[
    (
        "behavior",
        "Does the product do what it should, and would we notice if it stopped?",
        &[
            (
                "pieces",
                "Does each piece work on its own?",
                &["unit tests"],
            ),
            (
                "together",
                "Do the pieces work together?",
                &["integration tests", "contract tests"],
            ),
            (
                "journeys",
                "Can a real user finish the job?",
                &["end-to-end tests", "scripted walkthroughs"],
            ),
            (
                "appearance",
                "Does it still look right?",
                &["visual comparison"],
            ),
            (
                "surprises",
                "Does it survive inputs nobody thought of?",
                &["property testing", "fuzzing"],
            ),
            (
                "proof",
                "Can we prove a critical rule never breaks?",
                &["formal verification", "model checking"],
            ),
            (
                "sensitivity",
                "Would the tests notice a bug?",
                &["mutation testing", "planted faults"],
            ),
        ],
    ),
    (
        "code",
        "Is the code easy to change safely?",
        &[
            (
                "consistent",
                "Is the code consistent to read?",
                &["style rules", "formatters"],
            ),
            (
                "types",
                "Is data used the way it was meant to be?",
                &["type checking"],
            ),
            (
                "bugs",
                "Are patterns that usually mean a bug caught?",
                &["bug-focused lint rules"],
            ),
            (
                "tangled",
                "Is it kept from getting too tangled?",
                &["complexity limits", "dependency rules"],
            ),
            (
                "unused",
                "Is code nobody uses found?",
                &["dead code detection"],
            ),
            (
                "exceptions",
                "Would we notice people quietly switching rules off?",
                &["checks on ignores and exceptions"],
            ),
            (
                "parts",
                "Are screens built from the same parts, and would we notice when somebody makes up their own?",
                &[
                    "shared components that agents hear about before they start",
                    "named colors and sizes",
                    "a check for made-up ones",
                    "a known way to add a missing part",
                ],
            ),
        ],
    ),
    (
        "review",
        "Does someone other than the author check each change?",
        &[
            (
                "independent",
                "Does someone other than the author review each change?",
                &["a person", "a review service", "an agent called directly"],
            ),
            (
                "traceable",
                "Can each change be followed back to the request behind it?",
                &["linked work items"],
            ),
        ],
    ),
    (
        "secrets",
        "Would a leaked credential be caught?",
        &[
            (
                "new",
                "Would a credential in a new change be stopped?",
                &["scanning on commit, push or merge"],
            ),
            (
                "history",
                "Has the existing history been checked for credentials?",
                &["a full history scan"],
            ),
            (
                "cared-for",
                "Do we know where each credential is kept, who or what can use it, and how to replace \
                 it?",
                &[
                    "a place made for keeping credentials",
                    "access that ends by itself",
                    "a separate credential for each use",
                    "agents that get a result instead of the credential",
                    "a replacement that somebody has tried",
                ],
            ),
        ],
    ),
    (
        "security",
        "Has anyone looked for ways in?",
        &[
            (
                "code",
                "Are unsafe patterns in the code caught?",
                &["security scanning of source"],
            ),
            (
                "dependencies",
                "Would we hear about a known hole in something we depend on?",
                &["dependency alerts"],
            ),
            (
                "attack",
                "Has anyone tried to break in?",
                &["a penetration test", "scanning the running product"],
            ),
            (
                "entry",
                "Who can get into the live system, and can that access be taken away?",
                &[
                    "named accounts",
                    "short-lived access",
                    "a record of who connected",
                    "a rehearsed removal",
                ],
            ),
        ],
    ),
    (
        "load",
        "Will it hold up under real use?",
        &[
            (
                "speed",
                "Is it fast enough for one person?",
                &["speed budgets"],
            ),
            (
                "capacity",
                "Will it hold up under load?",
                &["load tests against a stated target"],
            ),
        ],
    ),
    (
        "access",
        "Can everyone use it?",
        &[(
            "accessible",
            "Can people using assistive technology finish the job?",
            &[
                "automated accessibility checks",
                "testing with assistive technology",
            ],
        )],
    ),
    (
        "shipping",
        "How does a change reach users, and can a bad one be stopped?",
        &[
            (
                "path",
                "Is there one agreed way for code to reach production?",
                &["trunk", "release branches", "environment branches"],
            ),
            (
                "gate",
                "Are the checks enforced somewhere nobody can skip?",
                &["required checks", "protected branches"],
            ),
            (
                "undo",
                "Can a bad release be undone, and has anyone tried?",
                &["rollback", "gradual rollout"],
            ),
            (
                "data",
                "Can stored data change shape without losing any?",
                &["rehearsed migrations"],
            ),
            (
                "keeps-up",
                "Do the checks finish quickly enough to keep up with the work?",
                &[
                    "splitting a long run",
                    "running a check only when a change can affect it",
                    "not testing the same commit twice",
                    "moving a slow check to after the merge",
                ],
            ),
            (
                "acted-on",
                "Does somebody act when a check fails?",
                &[
                    "a failure that stops the work",
                    "one place that shows what is failing",
                    "repairing or removing a check nobody reads",
                ],
            ),
        ],
    ),
    (
        "running",
        "Would we know if it broke, and could we recover?",
        &[
            (
                "alarms",
                "Would we know if it broke in production?",
                &["monitoring", "alerting"],
            ),
            (
                "cause",
                "When it breaks, can we find out why?",
                &[
                    "logs",
                    "error tracking",
                    "tracing one request through the system",
                    "a safe look at the running system",
                ],
            ),
            (
                "recovery",
                "Could we get the data back, and has anyone tried?",
                &["backups", "restore drills"],
            ),
            (
                "outcome",
                "Would we know if a change made things better or worse for the people who use it?",
                &[
                    "how many finish what they came for",
                    "support requests",
                    "sales",
                    "a regular survey",
                ],
            ),
        ],
    ),
    (
        "context",
        "Would an agent new to this project know what it needs to?",
        &[
            (
                "newcomer",
                "Could someone new finish real work here without guessing wrong?",
                &["fresh sessions redoing finished work"],
            ),
            (
                "purpose",
                "Is it written down what the product is for and what its words mean?",
                &["a short product brief", "a glossary"],
            ),
            (
                "limits",
                "Is it written down what must never happen, and why?",
                &["rules with reasons", "decision records"],
            ),
            (
                "operate",
                "Could someone new run it, check their work and do the recurring jobs?",
                &["setup notes", "skills", "runbooks"],
            ),
            (
                "intent",
                "Can someone tell what the tricky code is meant to do?",
                &["comments that say why", "a comment linter"],
            ),
            (
                "current",
                "Would we notice when something written down stops being true?",
                &["checks on documentation", "a fresh session now and then"],
            ),
            (
                "noise",
                "Is anything written down getting in the way?",
                &["a review of instructions"],
            ),
        ],
    ),
];

/// `area in AREAS`.
pub fn is_area(area: &str) -> bool {
    AREAS.iter().any(|(name, _, _)| *name == area)
}

/// One entry of `QUESTIONS`: `f"{area}.{key}"` with its area, question and examples.
pub struct Question {
    pub name: String,
    pub area: &'static str,
    pub ask: &'static str,
    pub examples: &'static [&'static str],
}

/// `QUESTIONS`, in Python's order (by area, then by key within the area).
pub fn questions() -> Vec<Question> {
    AREAS
        .iter()
        .flat_map(|(area, _, items)| {
            items.iter().map(move |(key, ask, examples)| Question {
                name: format!("{area}.{key}"),
                area,
                ask,
                examples,
            })
        })
        .collect()
}

/// `QUESTIONS.get(name)`.
pub fn question(name: &str) -> Option<Question> {
    questions().into_iter().find(|q| q.name == name)
}

/// `RESULTS`: the source says which checks exist. Only their results can answer these.
pub const RESULTS: &[&str] = &["shipping.keeps-up", "shipping.acted-on"];
/// `HISTORY`: how the summary of those results begins where an answer cites it.
pub const HISTORY: &str = "check-history:";
/// `EFFECTS`: what a change to the project's own pipeline does to the checks before a release.
pub const EFFECTS: &[(&str, &str)] = &[
    ("same", "every check still runs before a release"),
    ("later", "a check runs after the release instead"),
    ("fewer", "a check runs less often, or not at all"),
];

/// `MOMENTS`: when a safeguard can run, earliest first. The report says when one does. An agent
/// judges whether that is in time.
pub const MOMENTS: &[(&str, &str)] = &[
    ("agent", "while an agent works"),
    ("commit", "before a commit"),
    ("push", "before a push"),
    ("post", "before a comment or message is posted"),
    ("pull_request", "on a pull request"),
    ("merge", "before a merge"),
    ("main", "after a merge"),
    ("deploy", "before or after a deployment"),
    ("schedule", "on a schedule"),
    ("hand", "only when somebody starts it"),
];

/// `LEADS`: what the source scan noticed can point an agent at a question. It never answers one.
pub const LEADS: &[(&str, &[&str])] = &[
    ("behavior.pieces", &["tests"]),
    ("behavior.together", &["tests"]),
    ("behavior.journeys", &["journeys"]),
    ("behavior.sensitivity", &["effectiveness", "coverage"]),
    ("code.consistent", &["style", "format"]),
    ("code.types", &["types"]),
    ("code.bugs", &["style", "static_analysis"]),
    ("code.tangled", &["structure"]),
    ("code.unused", &["unused"]),
    ("code.exceptions", &["ratchet"]),
    ("review.independent", &["external_review"]),
    ("review.traceable", &["traceability"]),
    ("secrets.new", &["credentials"]),
    ("secrets.history", &["credentials"]),
    ("security.code", &["static_analysis"]),
    ("security.dependencies", &["dependencies"]),
    ("load.speed", &["performance"]),
    ("load.capacity", &["performance"]),
    ("access.accessible", &["accessibility"]),
    ("shipping.undo", &["recovery"]),
    ("running.alarms", &["monitoring"]),
    ("running.cause", &["monitoring"]),
    ("running.recovery", &["recovery"]),
    ("context.intent", &["comments"]),
];

/// `LEADS.get(question, ())`.
pub fn leads(question: &str) -> &'static [&'static str] {
    LEADS
        .iter()
        .find(|(q, _)| *q == question)
        .map_or(&[], |(_, props)| props)
}

/// `CONTROLS`: controls the factory runs itself, by the question each one speaks to.
pub const CONTROLS: &[(&str, &str)] = &[
    ("syntax", "code.bugs"),
    ("structure", "code.bugs"),
    ("style", "code.consistent"),
    ("accessibility", "access.accessible"),
    ("static_analysis", "security.code"),
    ("traceability", "code.exceptions"),
    ("effectiveness", "behavior.sensitivity"),
];

/// `CONTROLS.get(prop)`.
pub fn control(prop: &str) -> Option<&'static str> {
    CONTROLS.iter().find(|(p, _)| *p == prop).map(|(_, q)| *q)
}

/// `RULES.get(rule)`: the question a rule speaks to.
pub fn rule(rule: &str) -> Option<&'static str> {
    match rule {
        "ui.view-hook" | "ui.native-boundary" | "ui.fixture-import" => Some("code.tangled"),
        "ui.raw-color" => Some("code.parts"),
        _ => None,
    }
}

/// `RISKS`: order the first look by what the project touches. This never sets an answer.
pub const RISKS: &[(&str, &[&str])] = &[
    ("money", &["behavior", "review", "running", "shipping"]),
    ("identity", &["secrets", "security", "review", "behavior"]),
    ("personal_data", &["secrets", "security", "running"]),
    ("public", &["security", "load", "access", "running"]),
    ("storage", &["running", "shipping", "behavior"]),
];

/// `RISKS[risk]`: KeyError for a risk that is not listed.
pub fn risk(name: &str) -> Result<&'static [&'static str], mw_store::Error> {
    RISKS
        .iter()
        .find(|(r, _)| *r == name)
        .map(|(_, areas)| *areas)
        .ok_or_else(|| mw_store::Error::raised("KeyError"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// The tables as Python builds them (vectors/gen_port_y.py records `guardrail_questions.json`).
    #[test]
    fn tables_match_python() {
        let want = &crate::ops::testkit::vectors("guardrail_questions")[0];
        let rules: Vec<_> = [
            "ui.fixture-import",
            "ui.native-boundary",
            "ui.raw-color",
            "ui.view-hook",
        ]
        .iter()
        .map(|r| json!([r, rule(r)]))
        .collect();
        let got = json!({
            "areas": AREAS.iter().map(|(a, ask, items)| {
                json!([a, ask, items.iter().map(|(k, q, e)| json!([k, q, e])).collect::<Vec<_>>()])
            }).collect::<Vec<_>>(),
            "questions": questions().iter().map(|q| json!([q.name, q.area, q.ask, q.examples])).collect::<Vec<_>>(),
            "leads": LEADS.iter().map(|(q, p)| json!([q, p])).collect::<Vec<_>>(),
            "controls": CONTROLS.iter().map(|(p, q)| json!([p, q])).collect::<Vec<_>>(),
            "rules": rules,
            "risks": RISKS.iter().map(|(r, a)| {
                let mut a = a.to_vec();
                a.sort();
                json!([r, a])
            }).collect::<Vec<_>>(),
        });
        assert_eq!(&got, want);
        assert_eq!(rule("py.syntax"), None);
        assert!(risk("nothing").is_err());
    }
}
