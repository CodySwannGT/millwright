# How long did work wait?

Run `millwright guidance audit --project garden` and read `friction`. The same summary is available through the project-scoped `guidance_audit` MCP tool. Only an autonomous scheduling pass that checks admission can start or close an episode. Inspecting status, explaining a ticket or reading this report leaves the measurements unchanged.

## Interpreting the observations

A submitted, refined, ready or repair ticket waiting for admission can have several independent blockers. The scheduler records one episode per ticket and reason category. For example, a missing decision and its pending question count once. A busy worker and exhausted capacity also count once. Observing the same block during another cycle does not increment that count. A category that clears and later returns starts a new episode. New blocker details within one category do not restart its clock.

- `coverage` is `unobserved` before any samples and during manual operation or a pause. Historical measurements remain available. No observations cannot establish a friction-free queue.
- `affected_tickets` counts distinct tickets across categories. `historical_tickets` counts tickets with a closed episode. `current_tickets` counts tickets with a block at the last observation whose ticket and controller revisions still match. A changed ticket or interrupted admission mode leaves open observations `unconfirmed` pending another scheduling pass. A ticket may have both open and historical episodes.
- In `by_category`, `episodes` includes open and closed episodes. `repeat_episodes` counts recurrences after the first per ticket. `repeated_tickets` counts distinct tickets with a recurrence. The report separates `cleared`, `cancelled` and `departed` outcomes. Departure means the work left the admission queue without an observed clearance.
- `delay_seconds` sums measurable closed intervals from first observed blockage to observed clearance, cancellation or departure. `delayed` counts positive measured intervals. A terminal cancellation uses the ticket's recorded update time. `open_age_seconds`, when available, measures age since first observation as of report time. A clock reversal or changed controller revision can make an interval unmeasurable. Check `unmeasured` for closed intervals and `age_unknown` for current ones. Times use Unix seconds. Simultaneous categories overlap, so adding category delays can double-count elapsed time.
- `TICKETS` limits the report to the most recently changed ticket records. Check `truncated` for overflow. Each retains aggregate counts, current blocks and up to `HISTORY` recent closed episodes. The report lists up to `SAMPLES` episodes. `omitted_episodes` counts unsampled intervals among the included records. The durable event journal retains prior revisions.

These limits come from the [scheduler observations](../engine/friction.py).

<!-- mw-source: engine/friction.py -->
```python
HISTORY = 16
TICKETS = 512
SAMPLES = 64
```

These are observations at scheduler boundaries. A short block that comes and goes between passes can be missed. An inactive scheduler can leave the last observation stale. Inspect `health` alongside long waits. A delay alone says nothing about whether a check is justified.

## Owner review

Select a sample from `episodes`. Its opaque `id` identifies the per-ticket record. The owner can read that private record with `millwright record --kind friction --id "$ID"` and consult the ticket's history. The report omits raw reasons, ticket names, dependency identifiers and review text.

Use the sample's `episode` number and current record `rev` as `expected`. Provide a supporting observation or a reference to independently retained evidence. For example, a change requiring the consent of its owner could be reviewed as follows.

```sh
millwright friction review --project garden --id "$ID" --episode "$EPISODE" \
  --expected "$REV" --classification necessary --evidence "Review R17 confirmed consent was required"
```

The two classifications are `necessary` and `avoidable`. Only the owner can submit them through the authenticated controller. The MCP adapter remains read-only. Evidence must be nonempty and at most 2,048 UTF-8 bytes. Keep the original separately. The receipt stores the SHA256 of the trimmed UTF-8 evidence. Reread after a stale revision. Reclassification replaces the earlier label in current counts and preserves its journal entry. An episode outside the retained history cannot be reviewed through this operation.

No classification grants permission, edits a ticket, removes a control or changes scheduling. Use independent examples and the normal authorized change process to test whether a less costly control preserves the needed outcome.

Run `PYTHONPATH=tests python3 -B -m unittest -v test_friction` with the approved local Python image for commissioning. The `test_friction.Episodes` unit cases can run without Docker.
