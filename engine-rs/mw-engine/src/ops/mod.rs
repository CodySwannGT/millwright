//! Operation owners ported from `engine/*.py`, one Rust module per Python module.
//!
//! To add an owner: port the module faithfully, list its operations in `OPS` and every operation it
//! reaches through `c.call` in `CALLS`, and add one line to `OWNERS`. An operation is served by Rust
//! only when every operation its module may call is served too (`served`), so a request never needs
//! Python halfway through.

use crate::Handler;

pub mod access;
pub mod agent_limit;
pub mod agents;
pub mod assurance;
pub mod backup_reader;
pub mod backup_snapshot;
pub mod backup_storage;
pub mod bitwarden;
pub mod blind_checks;
pub mod capabilities;
pub mod check_history;
pub mod check_placement;
pub mod checkpoint_context;
pub mod ci_timing;
pub mod code_review;
pub mod commission_history;
pub mod core;
pub mod credential_text;
pub mod cut_off;
pub mod delivery;
pub mod delivery_baseline;
pub mod delivery_cases;
pub mod delivery_checks;
pub mod delivery_environment;
pub mod delivery_gateway;
pub mod delivery_inputs;
pub mod delivery_readiness;
pub mod delivery_recovery;
pub mod delivery_review;
pub mod delivery_rollout;
pub mod delivery_scope;
pub mod delivery_stack;
pub mod delivery_transport;
pub mod ebs;
pub mod economy;
pub mod economy_exchange;
pub mod economy_learn;
pub mod economy_replay;
pub mod economy_report;
pub mod economy_routes;
pub mod economy_trials;
pub mod embedded;
pub mod embedded_context;
pub mod enroll_inventory;
pub mod execution;
pub mod execution_docker;
pub mod execution_firecracker;
pub mod execution_study;
pub mod faster_checks;
pub mod faults;
pub mod feedback;
pub mod feedback_readiness;
pub mod friction;
pub mod github_actions;
pub mod github_app;
pub mod github_attempt;
pub mod github_reports;
pub mod guardrail_answers;
pub mod guardrail_corrections;
pub mod guardrail_history;
pub mod guardrail_inventory;
pub mod guardrail_look;
pub mod guardrail_outcome;
pub mod guardrail_questions;
pub mod guardrails;
pub mod guidance;
pub mod guidance_delivery;
pub mod guidance_facts;
pub mod guidance_patterns;
pub mod host_settings;
pub mod improvement;
pub mod index_rows;
pub mod intake;
pub mod intake_past;
pub mod intake_words;
pub mod intent;
pub mod intent_sources;
pub mod knowledge;
pub mod known;
pub mod machine_room;
pub mod metric_ci;
pub mod metric_events;
pub mod metric_exchange;
pub mod metric_outcomes;
pub mod metric_store;
pub mod metrics;
pub mod offline;
pub mod operations;
// `engine/ops.py`: the module keeps Python's name.
#[allow(clippy::module_inception)]
pub mod ops;
pub mod ops_controls;
pub mod ops_health;
pub mod ops_lisa;
pub mod ops_lisa_versions;
pub mod ops_retirement;
pub mod ops_writer;
pub mod outcome_evidence;
pub mod outcome_samples;
pub mod outside;
pub mod preview;
pub mod project_extend;
pub mod prose;
pub mod prospective;
pub mod publication;
pub mod publisher_recovery;
pub mod quality;
pub mod quality_assets;
pub mod quality_git;
pub mod quality_inventory;
pub mod quality_learning;
pub mod quality_native;
pub mod quality_packs;
pub mod reach;
pub mod readiness;
pub mod readiness_inventory;
pub mod readiness_operations;
pub mod readiness_outcomes;
pub mod recommended_level;
pub mod replay_bundle;
pub mod report_writer;
pub mod response_edits;
pub mod review_protocol;
pub mod review_study;
pub mod route_study;
pub mod scopes;
pub mod second_look;
pub mod signals;
pub mod standing;
#[cfg(test)]
pub mod testkit;
pub mod ticket_investigation;
pub mod ticket_issue;
pub mod ticket_notice;
pub mod ticket_people;
pub mod ticket_prepare;
pub mod ticket_refinement;
pub mod ticket_start;
pub mod ticket_voice;
pub mod trackers;
#[cfg(test)]
pub mod twin;
pub mod usual_words;
pub mod work;
pub mod worker_capacity;
pub mod worker_chunks;
pub mod worker_io;
pub mod worker_policy;
pub mod worker_transfer;
pub mod workspace_recovery;
pub mod workspace_storage;

/// A ported owner: the operations it handles, the operations it may call, and its handler.
pub struct Owner {
    pub module: &'static str,
    pub ops: &'static [&'static str],
    pub calls: &'static [&'static str],
    pub handle: Handler,
}

/// Every ported owner. One line per module.
pub const OWNERS: &[Owner] = &[
    core::OWNER,
    operations::OWNER,
    execution::OWNER,
    friction::OWNER,
    ticket_start::OWNER,
    github_app::OWNER,
    economy::OWNER,
    feedback::OWNER,
    code_review::OWNER,
    ops::OWNER,
    assurance::OWNER,
    delivery_environment::OWNER,
    capabilities::OWNER,
    signals::OWNER,
    access::OWNER,
    route_study::OWNER,
    metrics::OWNER,
    quality::OWNER,
    metric_outcomes::OWNER,
    knowledge::OWNER,
    project_extend::OWNER,
    prospective::OWNER,
    publication::OWNER,
    work::OWNER,
    worker_transfer::OWNER,
    worker_capacity::OWNER,
    agents::OWNER,
    github_actions::OWNER,
    economy_learn::OWNER,
    improvement::OWNER,
    delivery::OWNER,
    guardrails::OWNER,
    readiness::OWNER,
    intake::OWNER,
    outside::OWNER,
];

/// The handler of `op`, when its owner's group is switched on in this stage.
pub fn handler(op: &str) -> Option<Handler> {
    owner(op).map(|o| o.handle)
}

/// The owner of `op`, when its group is switched on in this stage.
fn owner(op: &str) -> Option<&'static Owner> {
    OWNERS
        .iter()
        .find(|o| o.ops.contains(&op))
        .filter(|o| crate::stage::module(o.module))
}

/// Whether `op` has a Rust owner, switched on in this stage or not.
pub fn owned(op: &str) -> bool {
    OWNERS.iter().any(|o| o.ops.contains(&op))
}

/// Whether `op` and every operation its owners declare that they call have Rust owners, whatever
/// the stage: then only the stage keeps it from Rust.
pub fn owned_closure(op: &str) -> bool {
    let mut seen: Vec<&str> = Vec::new();
    let mut stack = vec![op];
    while let Some(next) = stack.pop() {
        if seen.contains(&next) {
            continue;
        }
        seen.push(next);
        match OWNERS.iter().find(|o| o.ops.contains(&next)) {
            Some(o) => stack.extend(o.calls.iter().copied()),
            None => return false,
        }
    }
    true
}

/// Rust serves `op` only if its owner and, transitively, every operation that owner may call are
/// ported.
pub fn served(op: &str) -> bool {
    let mut seen: Vec<&str> = Vec::new();
    let mut stack = vec![op];
    while let Some(next) = stack.pop() {
        if seen.contains(&next) {
            continue;
        }
        seen.push(next);
        match owner(next) {
            Some(o) => stack.extend(o.calls.iter().copied()),
            None => return false,
        }
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_owner_has_a_group() {
        for o in OWNERS {
            assert!(
                crate::stage::MODULES.iter().any(|(m, _)| *m == o.module),
                "{} is in no group of engine-rs/landing.json",
                o.module
            );
        }
    }

    #[test]
    fn each_operation_has_one_owner() {
        let mut all: Vec<&str> = OWNERS.iter().flat_map(|o| o.ops.iter().copied()).collect();
        let n = all.len();
        all.sort();
        all.dedup();
        assert_eq!(all.len(), n, "an operation is listed by two owners");
    }

    #[test]
    fn ported_operations_match_the_python_catalog() {
        // Every Rust operation must exist in engine/operations.py with the same owner module.
        let catalog = std::fs::read_to_string(concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../../engine/operations.py"
        ))
        .expect("engine/operations.py");
        for o in OWNERS
            .iter()
            .filter(|o| !matches!(o.module, "core" | "operations"))
        {
            for op in o.ops {
                assert!(
                    catalog.contains(&format!("\"{op}\"")),
                    "{op} is not in operations.py"
                );
            }
        }
    }
}
