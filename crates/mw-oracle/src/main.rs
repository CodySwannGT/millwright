//! Differential oracle for the Rust migration. Reads JSON lines on stdin and checks mw-core
//! against what the Python engine stored:
//!   ["c", text]                                   canonical(parse(text)) must equal text
//!   ["e", kind, id, actor, at, data, prev, hash]  one event row, in stored order (checks the chain)
//!   ["end"]                                       finish the current chain and report its head
//! Prints one JSON summary line per chain and a final line; exits 1 on any mismatch.
use mw_core::{EventRow, canonical, verify_chain};
use serde_json::{Value, json};
use std::io::{self, BufRead, Write};

fn main() {
    let stdin = io::stdin();
    let mut out = io::stdout();
    let (mut texts, mut mismatches, mut chains) = (0usize, 0usize, 0usize);
    let mut events: Vec<Value> = Vec::new();
    let finish = |events: &mut Vec<Value>, out: &mut io::Stdout| -> bool {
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
        let result = verify_chain(&rows);
        let ok = result.is_ok();
        let line = match result {
            Ok((count, head)) => json!({"chain": "ok", "count": count, "head": head}),
            Err(e) => json!({"chain": "mismatch", "error": format!("{e:?}")}),
        };
        let _ = writeln!(out, "{line}");
        events.clear();
        ok
    };
    for line in stdin.lock().lines() {
        let line = line.expect("stdin");
        let item: Value = serde_json::from_str(&line).expect("one JSON array per line");
        match item[0].as_str() {
            Some("c") => {
                texts += 1;
                let text = item[1].as_str().expect("text");
                let parsed: Value = serde_json::from_str(text).expect("stored JSON");
                match canonical(&parsed) {
                    Ok(again) if again == text => {}
                    other => {
                        mismatches += 1;
                        if mismatches <= 20 {
                            let _ = writeln!(out, "{}", json!({"text": text, "rust": format!("{other:?}")}));
                        }
                    }
                }
            }
            Some("e") => events.push(item),
            Some("end") => {
                chains += 1;
                if !finish(&mut events, &mut out) {
                    mismatches += 1;
                }
            }
            _ => panic!("unknown line kind"),
        }
    }
    let _ = writeln!(out, "{}", json!({"texts": texts, "chains": chains, "mismatches": mismatches}));
    std::process::exit(i32::from(mismatches > 0));
}
