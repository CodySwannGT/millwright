//! Differential oracle for the Rust migration. Reads JSON lines on stdin and checks mw-core
//! against what the Python engine stored:
//!   ["expect", texts, chains, events]             required first line: the counts the feeder sent
//!   ["c", text]                                   canonical(parse(text)) must equal text
//!   ["e", kind, id, actor, at, data, prev, hash]  one event row, in stored order (checks the chain)
//!   ["end"]                                       finish the current chain
//! Fails (exit 1) on any mismatch, a count that differs from the declared one, a zero count, or
//! event rows left without ["end"]. Mismatch reports name only the kind, ordinal and lengths: stored
//! records can hold private data.
use mw_core::{EventRow, canonical, verify_chain};
use serde_json::{Value, json};
use std::io::{self, BufRead, Write};
use std::process::ExitCode;

fn chain_ok(events: &[Value]) -> Result<(usize, String), String> {
    let rows: Vec<EventRow> = events
        .iter()
        .map(|e| EventRow {
            kind: &e[1],
            id: &e[2],
            actor: &e[3],
            at: &e[4],
            data: &e[5],
            prev: &e[6],
            hash: e[7].as_str().unwrap_or(""),
        })
        .collect();
    verify_chain(&rows).map_err(|e| format!("{e:?}"))
}

fn main() -> ExitCode {
    let mut out = io::stdout();
    let mut write_failed = false;
    let mut report = |line: Value| {
        if writeln!(out, "{line}").is_err() {
            write_failed = true;
        }
    };
    let (mut texts, mut chains, mut events_seen, mut mismatches) = (0usize, 0usize, 0usize, 0usize);
    let mut expected: Option<(u64, u64, u64)> = None;
    let mut events: Vec<Value> = Vec::new();
    for (ordinal, line) in io::stdin().lock().lines().enumerate() {
        let Ok(line) = line else {
            report(json!({"error": "unreadable input", "line": ordinal}));
            return ExitCode::FAILURE;
        };
        let Ok(item) = serde_json::from_str::<Value>(&line) else {
            report(json!({"error": "not JSON", "line": ordinal}));
            return ExitCode::FAILURE;
        };
        // Each line kind has a fixed shape; anything else is refused.
        let arity = item.as_array().map_or(0, Vec::len);
        let shape_ok = match item[0].as_str() {
            Some("expect") => arity == 4,
            Some("c") => arity == 2 && item[1].is_string(),
            Some("e") => arity == 8,
            Some("end") => arity == 1,
            _ => false,
        };
        if !shape_ok {
            report(json!({"error": "malformed line", "line": ordinal}));
            return ExitCode::FAILURE;
        }
        match (ordinal, item[0].as_str()) {
            (0, Some("expect")) => {
                expected = match (item[1].as_u64(), item[2].as_u64(), item[3].as_u64()) {
                    (Some(t), Some(c), Some(e)) => Some((t, c, e)),
                    _ => None,
                }
            }
            (0, _) => {
                report(json!({"error": "first line must declare expected counts"}));
                return ExitCode::FAILURE;
            }
            (_, Some("c")) => {
                texts += 1;
                let text = item[1].as_str().unwrap_or("");
                let same = serde_json::from_str::<Value>(text)
                    .ok()
                    .and_then(|v| canonical(&v).ok())
                    .is_some_and(|again| again == text);
                if !same {
                    mismatches += 1;
                    report(json!({"mismatch": "text", "ordinal": texts, "length": text.len()}));
                }
            }
            (_, Some("e")) => {
                events_seen += 1;
                events.push(item);
            }
            (_, Some("end")) => {
                chains += 1;
                match chain_ok(&events) {
                    Ok((count, head)) => {
                        report(json!({"chain": chains, "count": count, "head": head}))
                    }
                    Err(error) => {
                        mismatches += 1;
                        report(
                            json!({"mismatch": "chain", "ordinal": chains, "rows": events.len(), "error": error}),
                        );
                    }
                }
                events.clear();
            }
            _ => {
                report(json!({"error": "unknown line kind", "line": ordinal}));
                return ExitCode::FAILURE;
            }
        }
    }
    let mut failed = mismatches > 0;
    if !events.is_empty() {
        report(json!({"error": "event rows without end", "rows": events.len()}));
        failed = true;
    }
    match expected {
        Some((t, c, e))
            if t == texts as u64 && c == chains as u64 && e == events_seen as u64 && t > 0 => {}
        _ => {
            report(
                json!({"error": "counts differ from the declaration or are zero", "declared": expected.map(|(t, c, e)| [t, c, e])}),
            );
            failed = true;
        }
    }
    report(
        json!({"texts": texts, "chains": chains, "events": events_seen, "mismatches": mismatches, "ok": !failed}),
    );
    drop(report);
    if write_failed || io::stdout().flush().is_err() {
        return ExitCode::FAILURE;
    }
    if failed {
        ExitCode::FAILURE
    } else {
        ExitCode::SUCCESS
    }
}
