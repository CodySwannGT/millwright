//! `engine/outside.py`: agents outside the factory ask what it knows and open tickets, each place
//! with its own key.
//!
//! Python serves all of it (engine-rs/routed.json). A request with an `outside:` token never
//! reaches Rust (`mw_engine::dispatch` declines every restricted caller but an inspector), and the
//! owner's `outside.*` operations go to Python here, before any effect, so that how often they come
//! can be counted.

use mw_store::{Error, Store};
use serde_json::Value;

/// The name of this module's routed change.
pub const ROUTE: &str = "outside";

pub const OWNER: super::Owner = super::Owner {
    module: "outside",
    ops: &[
        "outside.allow",
        "outside.list",
        "outside.revoke",
        "outside.projects",
        "outside.ask",
        "outside.tickets",
        "outside.open",
    ],
    calls: &[],
    handle,
};

pub fn handle(_c: &mut Store, _op: &str, _a: &Value) -> Result<Value, Error> {
    Err(crate::routed(ROUTE))
}
