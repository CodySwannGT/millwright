# Reviewing guidance under load

An autonomous `tick` gives eligible incidents first priority. After an ordinary dispatch it commits the ticket outcome, then checks for due optional guidance even when other tickets remain eligible. The caller receives the dispatched ticket's result. The review runs synchronously, so an evaluation can add latency to that tick.

* Incident dispatch skips this review. Another eligible incident, a pause or disabled autonomy at review time also defers it. Sustained incident traffic can delay guidance review.
* A due active lesson without a covering registration gets one linked maintenance ticket. It starts unauthorized. Check the lesson's `review` and the ticket's `explain` result. Further ticks recognize that link and preserve the instruction.
* The scheduler attempts at most one due guidance evaluation after ordinary work. Registration, profile and evaluator revisions, expiration, budgets, local capacity and assignment checks still apply. A dispatch does not grant permission to run a trial. Idle ticks retain broader maintenance, including other trial types.

For enrollment and the full case format see [protected comparisons](economy.md). Use the same profile for both arms of a guidance test. Supply independent expected answers and measure whether removing one instruction preserves outcomes while reducing context. A usage receipt records the worker's acknowledgment. It cannot by itself justify removal, and silence alone cannot establish that an instruction was useless.

Set `recurring` to true for continued monitoring within the grant. The next cycle can start after the configured interval or after `review_after` comparable launches. Evaluations themselves do not advance that count. Each cycle incorporates another registered set of `followups`, if available, and retains earlier cases. A detected regression can restore retired guidance. Inspect `last_review` on the lesson and follow its evaluation ID to the recorded casebook, profile revisions, outcomes and evidence. An expired grant cannot cover future reviews.

## Local regression

With the normal acceptance prerequisites installed, run this from the checkout.

```sh
PYTHONPATH=tests python3 -B -m unittest -v test_maintenance
```

The test uses disposable Git repositories and a pinned deterministic local worker. Ordinary work stays eligible throughout. It checks that manual and paused ticks leave reviews untouched, that incidents take priority even when a dispatch makes one newly eligible, and that a due lesson without a registered trial gets a single unauthorized ticket. It also rejects substituted profiles and injected scores at registration.

The controller grades exact outputs twice per input, using the same worker with and without the instruction. Each ordinary dispatch still returns its own completed release. The test expects the following results without a direct learning scan.

| Dispatch | Instruction and held-out inputs | Correct with guidance | Correct without | Expected decision |
| --- | --- | ---: | ---: | --- |
| First summary | Acknowledged instruction on current cases | 8/8 | 8/8 | Retire after measuring context savings |
| Second summary | Unacknowledged instruction on discount cases | 8/8 | 0/8 | Retain |
| Third summary | Retired instruction on current and legacy cases | 16/16 | 8/16 | Restore |

A final summary runs under a revised worker profile. The old registration cannot authorize a comparison on the new revision. The test checks for a pending review and no additional evaluation.

## Shared instructions

The mandate in AGENTS.md supplies ownership, authority, independent checks and design principles to every brief. Three optional practices previously sent in that mandate are available in the [supplement catalog](optional-guidance.json). The catalog is packaged with the controller. An adopted repository cannot change it. Existing project files stay intact on upgrade. A project that keeps older instructions locally may still send them through another channel.

To enroll a supplement with the existing lesson protocol, use the ID of a relevant ticket and an authorized profile. Use `shared` in place of `instruction`.

```sh
millwright learning add '{"id":"portal-sources","ticket":"MW-EXAMPLE","case":"Trace a copied requirement to its origin","shared":"source-links","profile":"research","due":1}'
millwright guidance audit --project portal
```

Replace the example identifiers. A due time of 1 makes the lesson immediately eligible for review. The lesson stores the selected text at enrollment. Compare the lesson digest to the catalog digest after upgrades. The mandatory core cannot be selected for removal. Omission applies only to the registered lesson in its project, profile and optional area. It never rewrites AGENTS.md.

The report includes `mandate_bytes`, `maintenance`, [friction](friction.md) and [quality](quality-learning.md). The maintenance view sorts by due time, returns up to 128 lessons and reports omissions. Check for a missing registration before expecting automatic evaluation. A registered suite can still wait for capacity, budget or project admission. Look up its record for the next due time and any deferral reason. On a manual installation an authorized operator can request `learning scan` to run due maintenance within existing grants.

A revised profile restores its optional advice and marks it due. A previous acknowledgment cannot support a new retirement. Register fresh protected cases for the new revision. A completed protected comparison supersedes an untouched review request when it accepts removal or demonstrates a regression. The original ticket remains in history. If the operator has already changed the review ticket, reconcile it separately.
