# Resolve missing intent

Start from the outcome. Read the linked product problem, success criteria, exclusions and current decisions in the assignment context. Check what the product actually does. Test a reversible assumption yourself when that fits the mandate. Reserve a shared question for a material choice that belongs to someone else.

For example, a website denies cancellation 30 hours before a visit. The API allows it. Both behaviors can be reproduced. Neither tells us which policy the scheduling owner wants. A helper that assumes 24 hours is another observation, even if the test passes.

## Connect evidence to a decision

An authorized operator can include this entry in the project policy at creation or adoption. For existing projects, read the current project first. Merge the entry into the complete policy and submit it with the expected project revision using `project.policy`. That operation replaces policy. Preserve all checks, grants and other controls.

```json
{
  "intent": {
    "calendar.notice": {
      "scope": "Routine residential visits",
      "audience": ["scheduling-owner"],
      "fields": {
        "hours": {
          "type": "integer",
          "label": "How many elapsed hours of notice are required?",
          "sources": [
            {"repo":"api","path":"settings.json","pointer":"/routine/hours"},
            {"repo":"web","path":"rule.py","before":"seconds >= ","after":" * 3600"}
          ]
        },
        "inclusive": {"type":"boolean","label":"Does the exact cutoff qualify?"},
        "existing": {"type":"boolean","label":"Does this apply to existing visits?"}
      }
    }
  }
}
```

Use distinct rule IDs across projects and scopes. Link only dependent tickets with `"rules":["calendar.notice"]`. The rule ID is an explicit dependency. Ticket text, incoming reports and source files cannot grant themselves authority. Leave ordinary engineering choices to the worker. Without an intent entry the existing manual decision protocol still works.

Give each material field a short, stable label. A label change reopens that field for decisions recorded with labels. Give a change of meaning a new rule ID when migrating legacy decisions without labels. Use a typed JSON Pointer or a unique literal match on one line. An empty delimiter anchors to the corresponding line boundary. Strings are printable with up to 512 characters, integers are in the exact interoperable range of ±(2⁵³ − 1), and booleans require true or false. A field can omit sources.

Choose only non-sensitive evidence safe for authorized readers of this project, its journal, agent context and MCP server. The reader inspects committed regular files at local mirror heads. It skips links, recognized private paths and binary content. It records gaps for ambiguous, invalid or unavailable evidence. Each rule permits 64 fields and 128 selectors with up to 16 per field. Each read has a 10-second Git and extraction budget, 256 KiB per file and 2 MiB overall. The observations establish neither the deployed revision nor the behavior of running code. Reproduce important outcomes independently.

## Inspect, answer and recover

```sh
millwright intent inspect --project calendar --rule calendar.notice
millwright intent reconcile --project calendar --rule calendar.notice
```

Inspection is read-only. The scoped MCP tool `intent_inspect` takes the same project and rule. Review the revision and source for each observation, gaps, options, conflicts, effective decision, known values, missing fields and linked tickets. Reconciliation persists or updates a pending question. Submitting or revising linked tickets, changing policy, refreshing source and withdrawing a decision already trigger reconciliation. An unchanged request retains its revision. Refresh the mirror before relying on upstream changes.

The question is stored before notification. Configured chat routes can deliver it to an authorized audience. The automatically composed text uses policy labels and counts and leaves the raw source values in the scoped view. No chat account is required. From an authorized controller, replace the ID and revision below with those read from the current question.

```sh
millwright decision answer '{"question":"QUESTION_ID","expected":1,"answer":{"hours":24}}'
```

An authenticated partial reply narrows the same question and advances its revision. Inspect again. Answer only the outstanding fields, for example `{"inclusive":true,"existing":true}`. Partial replies have no governing force. A change to the evidence or rule invalidates the pending draft. If the snapshot changed outside a refresh, reconcile again before answering. Ticket membership changes also require a fresh revision. A complete decision applies to other tickets with the same dependency. New observations cannot silently override it. A scheduled replacement takes effect at the specified time. Use `decision.revise` with the complete replacement or request a specific correction with `decision.ask` and retain the other effective fields.

A fresh worker receives the governing answer and revision. When a verified draft becomes stale, recovery preserves its checkpoint and can return it to the queue before any landing starts. Ordinary budget, scope, access, checks and admission rules still apply. Once landing has begun, reconcile any effects before retrying.

Run `PYTHONPATH=tests python3 -B -m unittest -v test_intent test_intent_sources test_quality_mcp test_control.Control.test_J2` from a built checkout with the documented sandbox prerequisites. The journey uses local signed chat receivers and deterministic sandbox processes. It replays both repositories before and after the policy change.
