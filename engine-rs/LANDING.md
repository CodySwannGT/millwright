# Landing the Rust engine as a series of releases

The port on `rust/scripts` (#337) is one change of 28.9 MiB against 1.40.66: `git diff --binary`, as
`.github/previous.py` hands it to the published program. The published program refuses a request over
16 MiB (`LIMIT` in src/main.rs), so the port cannot land in one release. It lands in nine instead.
Each one is under 10 MiB against the release before it, which leaves room for other changes in the same
release. Vectors stay readable JSON.

`engine-rs/landing.json` lists the groups in order, and `engine-rs/tools/landing.py` measures them:

    python3 -I -B engine-rs/tools/landing.py PUBLISHED MAIN

PUBLISHED is the version the first release is compared with. MAIN is the commit of main that the branch
last merged. The tool builds each release's tree from PUBLISHED, plus the files of its group and of
every group before it, as the branch has them. It measures the trees and lists the operations that each
release adds to those Rust serves. It writes only objects and a temporary index. It fails if a module
or a changed file has no group, or if an operation is never served.

## What a group is

The Rust code cannot be split by module. 103 of the 146 modules in `mw-engine/src/ops` reach each
other in one cycle: delivery calls economy, economy calls quality, quality calls delivery, and so on.
Cutting the cycle would mean stubbing about a hundred modules and removing the stubs again, one release
at a time. So **all engine code ships in the first release, and none of it is served.** Each later
release switches a group on, adding:

- the group's lines in `ops::OWNERS`. Rust serves an operation only when `ops::served` finds its owner
  and, transitively, every operation it may call in OWNERS. An owner whose calls reach a later group
  waits for that group without any extra code.
- the tests at the end of the group's module files (`#[cfg(test)] mod tests`).
- its vectors, its shadow fixtures and its differential tests.
- its cases in `tests/engine_switch.rs`, and its lines in `.github/workflows/checks.yml` and
  `.github/smoke_times.json`.

A file that is named after a module goes with that module. Any other file is listed in `landing.json`.

## The releases

Sizes are in MiB. Measured on 3110f440, against 1.40.66 (e77bc47a) and main 2949f332.

| # | Group | Over the release before | Over the one before that | Over 1.40.66 | Files | Owners switched on |
|---|---|---|---|---|---|---|
| 1 | foundation | 7.85 | 7.85 | 7.85 | 234 | none |
| 2 | platform | 1.83 | 9.67 | 9.67 | 62 | access, agents, capabilities, core, operations, outside, worker_capacity, worker_transfer |
| 3 | delivery | 3.90 | 5.73 | 13.56 | 98 | code_review, delivery, delivery_environment, execution, github_actions, github_app, project_extend, publication |
| 4 | economy | 2.40 | 6.30 | 15.96 | 76 | economy, economy_learn, metric_outcomes, metrics, prospective, route_study |
| 5 | quality | 5.23 | 7.63 | 21.18 | 130 | assurance, feedback, friction, guardrails, improvement, intake, knowledge, quality, readiness |
| 6 | commands | 0.23 | 5.46 | 21.41 | 21 | none (command-line ports) |
| 7 | work | 0.89 | 1.12 | 22.30 | 50 | signals, ticket_start, work |
| 8 | operations | 6.58 | 7.47 | 28.88 | 70 | ops |
| 9 | guardrail_look | measured when ported | | | | guardrail_look's route goes; check_history |

"The one before that" is the size if a release fails and is never published, so that the next release
is compared with the last published one. Every pair stays under 10 MiB.

The file counts and sizes above use the branch's files as they are. A cut also changes a few files by
hand: OWNERS, `tests/engine_switch.rs`, checks.yml, and the command dispatch in src/main.rs. These
changes are a few kilobytes.

### 1. Foundation

**Contents:**
- the workspace, mw-core, mw-store, mw-shadow and mw-oracle;
- pylib and `py`, with their vectors (tarfile, toml, text, fnmatch, worker_io);
- the twin kit (`ops/twin.rs`, `ops/testkit.rs`) and the shadow runner;
- `tools/pin-sources.py`, `tests/sources.rs`, `ported.json` and `routed.json`;
- PORTING.md;
- the engine switch (`MW_ENGINE`, the fallback record);
- checks.yml's fmt, clippy, Rust tests and Python 3.14.3 steps;
- all engine code, without its tests.

OWNERS is empty, and the command-line dispatch runs the scripts as 1.40.66 does.

**For operators:** nothing changes. Every request and command runs on Python as before. The package is
larger. `MW_ENGINE=python` is accepted and changes nothing yet. No fallback record is written, because
Rust is never tried.

**Depends on:** nothing.

### 2. Platform

**For operators:** 33 operations are served by Rust, with the same answers and stored bytes. If Rust
cannot serve one exactly, it hands it to Python before any effect and notes that in the private
fallback record. `MW_ENGINE=python` sends everything back to Python.

**Operations:** `access.grant`, `access.revoke`, `audit.verify`, `capability.bind`, `capability.inventory`, `capability.observe`, `evidence`, `help`, `list`, `logs`, `outside.allow`, `outside.ask`, `outside.list`, `outside.open`, `outside.projects`, `outside.revoke`, `outside.tickets`, `platform.notes`, `preview`, `profile.inspect`, `profile.probe`, `profile.put`, `record`, `shell.clone`, `worker.capacity`, `worker.checkout`, `worker.chunk`, `worker.heartbeat`, `worker.pull`, `worker.return`, `workspace.list`, `workspace.recover`, `workspace.storage`.

**Depends on:** the foundation.

### 3. Delivery

**For operators:** 51 operations for checks, environments, execution, git, releases and reviews. The
`github.*` operations whose owner records metrics wait for release 4. `git.connect`, `git.fetch` and
`git.publish` wait for release 7.

**Operations:** `check.baseline`, `check.edit`, `check.exception`, `check.plan`, `check.post_deploy`, `check.run`, `check.show`, `environment.attest`, `environment.native`, `environment.plan`, `environment.prepare`, `environment.reset`, `environment.stop`, `execution.compare`, `execution.configure`, `execution.plan`, `execution.sandbox`, `git.commit`, `git.land`, `git.pr`, `git.prepare`, `git.prune`, `github.disable`, `github.inventory`, `github.setup`, `github.status`, `notes.compensate`, `notes.draft`, `notes.feed`, `notes.publish`, `operation.plan`, `project.extend`, `release.cancel_unsent`, `release.correct`, `release.entitle`, `release.gateway`, `release.history`, `release.list`, `release.observe`, `release.preview`, `release.readback`, `release.reconcile`, `release.request`, `release.revoke`, `release.rollback`, `release.run`, `release.stop`, `review.record`, `review.request`, `review.status`, `schema.evolve`.

**Depends on:** the foundation. Two of its owners call later groups, so their operations wait:
`github_actions` (metrics, release 4) and `publication` (quality and work, release 7).

### 4. Economy

**For operators:** 73 operations for cost, capacity, diagnostics, experiments, learning, metrics and
routing. The `github.*` operations whose owner calls `metrics.record` go live here too. The `effort.*`
operations wait for release 5, because they call `handoff.note`.

**Operations:** `capacity.import`, `capacity.measure`, `capacity.sample`, `capacity.set`, `cost.list`, `cost.policy`, `cost.results`, `cost.routes`, `cost.usage`, `diagnostic.capture`, `diagnostic.export`, `diagnostic.followup`, `diagnostic.replay`, `experiment.evaluate`, `experiment.expose`, `experiment.reverse`, `experiment.start`, `github.attempt`, `github.checks`, `github.comment`, `github.delivery`, `github.issue`, `github.merge`, `github.observe`, `github.report`, `github.reports`, `learning.add`, `learning.approve`, `learning.compare`, `learning.drift`, `learning.export`, `learning.identity`, `learning.pin`, `learning.propose`, `learning.publisher`, `learning.qualify`, `learning.receive`, `learning.register`, `learning.report`, `learning.run`, `learning.scan`, `learning.sharing`, `learning.status`, `learning.trust`, `metrics.allocate`, `metrics.catalog`, `metrics.compare`, `metrics.deployment`, `metrics.explain`, `metrics.export`, `metrics.history`, `metrics.identity`, `metrics.import`, `metrics.intervals`, `metrics.otlp`, `metrics.query`, `metrics.reconcile`, `metrics.record`, `metrics.scan`, `metrics.score`, `metrics.share`, `metrics.status`, `metrics.stops`, `metrics.timeline`, `metrics.trust`, `objective.record`, `objective.result`, `objective.set`, `quote`, `reproduce`, `routing.fit`, `routing.score`, `routing.study`.

**Depends on:** delivery. `github_actions` is a delivery owner, and its operations are served
once `metrics.record` is. `prospective` calls `handoff.note`, from release 5.

### 5. Quality

**For operators:** 77 operations for assurance, checks, decisions, feedback, guardrails (not the look),
guidance, improvement, intake, intent, missions, the ontology, projects and quality. Docs change with
them: feedback.md, guidance-facts.md and quality.md.

**Operations:** `assurance.configure`, `assurance.plan`, `check.calibration`, `check.debt`, `check.periodic`, `check.predict`, `claim.record`, `context`, `decision.answer`, `decision.ask`, `decision.revise`, `discover`, `effort.abandon`, `effort.advance`, `effort.report`, `effort.resume`, `effort.start`, `feedback.plan`, `feedback.report`, `feedback.usage`, `friction.review`, `guardrail.assess`, `guardrail.choose`, `guardrail.correct`, `guidance.audit`, `guidance.selection`, `handoff.note`, `handoff.packet`, `improvement.next`, `improvement.plan`, `improvement.run`, `improvement.withdraw`, `intake.answer`, `intake.attempt`, `intake.begin`, `intake.compare`, `intake.finish`, `intake.grade`, `intake.note`, `intake.past`, `intake.propose`, `intake.repair`, `intake.settle`, `intake.sheet`, `intake.status`, `intake.tasks`, `intent.inspect`, `intent.reconcile`, `mission.portfolio`, `mission.retire`, `mission.scan`, `mission.set`, `mission.status`, `ontology.ask`, `ontology.impact`, `ontology.index`, `ontology.put`, `ontology.rebuild`, `ontology.search`, `ontology.validate`, `prd.coverage`, `prd.put`, `product.discover`, `project.adopt`, `project.create`, `project.inventory`, `project.policy`, `project.refresh`, `quality.evaluate`, `quality.guardrails`, `quality.inventory`, `quality.packs`, `quality.prove`, `quality.restore`, `quality.retire`, `quality.review`, `quality.scan`.

**Depends on:** platform (`knowledge` calls `audit.verify`) and economy (the `effort.*`
operations, owned by `prospective`).

### 6. Commands

**For operators:** these commands run in the same process instead of starting Python:
- `ci observe`, `ci baseline` and `ci collect`;
- `enroll`, `session`, `gateway` and `factory agent`/`mcp`;
- `review`, `metrics page` and `quality-gate`.

Each one hands a command line it cannot reproduce to its script, before any effect.
- `scripts/evidence_page.py`, `quality_gate.py` and `reviewer.py` become thin callers of the binary.
- The release lane runs `bin/millwright quality-gate`.
- README and docs/code-review.md say so.
- The Python differentials (`tests/test_*_engines.py`, `checkout_ci_collect_engines`) come with
  this release.

`ci history` stays a script, and `scripts/ci_history.py` is ported later.

**Depends on:** code from platform (`embedded`, `review_protocol`), delivery (`github_app`,
`enroll_inventory`, `quality_git`, `quality_assets`, `review_study`), economy (`metric_ci`, `ci_timing`,
`metric_exchange`, `outcome_evidence`), quality (`guidance_facts`, `quality_packs`) and operations
(`replay_bundle`). These are library calls, not served operations, so the commands follow the groups
whose tests cover them. `replay_bundle`'s vectors land in release 8, and the commands' own differentials
cover its use here.

### 7. Work

**For operators:** 44 operations, among them the factory's core: `status`, `tick`, `dispatch`,
`run`, `ticket.*`, `claim`, `commission` and `integrations.*`. `git.connect`, `git.fetch` and
`git.publish` go live here, because their owner calls `integrations.send` and `ontology.index`. A ticket
whose guardrails are looked at stays on Python until release 9.

**Operations:** `callback`, `chat.notify`, `chat.receive`, `claim`, `commission`, `configure`, `dispatch`, `doctor`, `effects.reconcile`, `explain`, `export`, `foreman`, `git.connect`, `git.fetch`, `git.publish`, `history`, `integrations.configure`, `integrations.discover`, `integrations.handoff`, `integrations.plan`, `integrations.remove`, `integrations.send`, `integrations.status`, `integrations.sync`, `integrations.test`, `pause`, `recover`, `resume`, `run`, `signals.accept`, `signals.batch`, `signals.local`, `start.set`, `start.show`, `status`, `suspend`, `tick`, `ticket.cancel`, `ticket.hold`, `ticket.refine`, `ticket.reject`, `ticket.revise`, `ticket.submit`, `ticket.timeline`.

**Depends on:** delivery (`publication`, whose calls are served from here) and quality
(`ontology.index`).

### 8. Operations

**For operators:** 25 operations that update, roll back, back up, restore, provision and check health.
They come late on purpose. Until this release, `update`, `platform.rollback`, `backup` and `restore` run
on Python. That is the code each earlier release was rehearsed and rolled back with, so going back to a
previous version never depends on code that release switched on.

**Operations:** `archive`, `backup`, `backup.receipt`, `backup.staged`, `credential.grant`, `credential.revoke`, `credential.use`, `health`, `health.configure`, `health.refresh`, `invite`, `join`, `migration.callback`, `offboard`, `platform.rollback`, `platform.status`, `preflight`, `project.migrate`, `provision`, `restore`, `restore.checked`, `schedule.record`, `update`, `worker.reach`, `worker.revoke`.

**Depends on:** platform (`audit.verify`).

### 9. guardrail_look, with check_history

**For operators:** a ticket whose guardrails are looked at runs on Rust. So does `tick` when a look is
scheduled. `routed.json` becomes empty. This release carries the port of `engine/guardrail_look.py` and
`engine/check_history.py`, with their vectors and differentials. Its size is measured when the port is
done.

**Depends on:** all before.

## Code that runs before its tests land

The groups switch on operations, not code. A served operation calls library code in modules whose
groups come later. Counted by module, 103 modules can be reached from release 2 onwards. The real number
is smaller, because the count follows module references and not function calls. So for a few releases,
some code runs whose own unit vectors are not yet in the package. Three things cover this:

- **Each release is cut from a branch commit whose full Checks run passed**, apart from the size step.
  That run includes every vector and differential. The cut copies code byte for byte from that commit.
  So the code in every release has passed the whole suite, and only the package's copy of the tests is
  partial.
- **Each release's own differentials** compare the served operations with Python on twin homes: their
  answers, records and events. They cover the library code on those paths.
- **Going back to the previous version** returns the group to Python. `MW_ENGINE=python` does that at
  any time without an update.

## Cutting a release

1. Merge main into `rust/scripts`, port what changed, and wait for a green Checks run.
2. Run `landing.py` against the published version and that main commit, and take the group's tree.
3. Make the hand changes: OWNERS, engine_switch.rs, checks.yml and smoke_times.json, the command
   dispatch (release 6), and the scripts.
4. Build, lint and test the tree in isolation: fmt, clippy, `cargo test`, the group's differentials
   and shadows, and pin-sources.
5. Open the release's PR from that tree on top of main.

The last release's tree is the branch's tree. The tool's last line shows what the last tree leaves out
of the branch: only main's own changes since the published version.

A main change to a ported Python file still has to be ported before the next cut, as now: pin-sources
fails otherwise. Every release carries every pin, because it carries all the code.
