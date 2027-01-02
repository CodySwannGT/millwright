# Landing the Rust engine as a series of releases

The port on `rust/scripts` (#337) is one change of about 31 MiB against 1.40.70, measured as the request
`.github/previous.py` sends the published program: `git diff --binary` inside JSON with ASCII escapes.
The published program refuses a request over 16 MiB (`LIMIT` in src/main.rs), so the port cannot land
in one release. It lands in nine. Each is under 10 MiB against the release before it and against the
one before that, so a release that fails can be skipped, and there is room for other changes. Vectors
stay readable JSON.

`engine-rs/landing.json` lists the groups in order. `engine-rs/tools/landing.py` builds and measures
each release:

    python3 -I -B engine-rs/tools/landing.py PUBLISHED MAIN [HEAD] [--take-in BINARY] [--json FILE] [--plan]

PUBLISHED is the version the first release is compared with, MAIN the commit of main the branch last
merged. The tool builds each release's tree from PUBLISHED plus the files of its group and the groups
before it, as the branch has them, with `engine-rs/stage` naming its group. It commits each tree (to the
object database only), measures the requests, and lists the entry points and operations each release
switches on. It fails when a module or changed file has no group, when an operation of
engine/operations.py has no Rust owner and no reason in `unowned`, when an owned operation is never
served, or when a release is over 10 MiB. With `--take-in`, the published program (an installed
`bin/millwright`) takes in each release over the one before it, as previous.py has it take in a
candidate, and must refuse nothing.

The table of releases and each release's list of operations below are generated: landing.py writes
them with `--plan`, between `<!-- landing.py: ... -->` markers, and fails when the lists at HEAD
differ from what it derives. Sizes change with every commit, so they are rewritten, not checked.

## The stage

The Rust code cannot be split by module. 103 of the 146 modules in `mw-engine/src/ops` reach each other
in one cycle: delivery calls economy, economy calls quality, quality calls delivery, and so on. So **all
engine code ships in the first release**, and each release switches on one more group. What a build
switches on is a build-time value, not a hand edit:

- `engine-rs/stage` names the last group on. `MW_LANDING_STAGE` overrides it for one build.
  `mw-engine/build.rs` reads it with landing.json and generates `mw_engine::stage`.
- An owner in `ops::OWNERS` serves only when its module's group is on (`ops::handler`, `ops::served`).
  `lib::call` to an operation whose group is off returns a fallback (`held`).
- Every Rust entry point outside `dispatch` is named in landing.json (`entries`) and runs Rust only
  when its group is on, and the operator has not chosen Python (`engine::rust`, src/engine.rs):

  | Entry point | Where | Group | Before its stage, or with Python chosen |
  |---|---|---|---|
  | `controller` | `engine::serve`: every controller request, `rpc`, the socket service, its poll, `engine::prepare` | platform | `engine/controller.py`, as 1.40.70 runs it, with nothing recorded |
  | `embed` | `engine::embedded` (`millwright embed`) | platform | `engine/embedded.py` |
  | `tunnel` | `tunnel::start` and its loopback service (`--host ALIAS preview`) | commands | `engine/ops_tunnel.py` |
  | `metrics_page`, `review`, `quality_gate` | `millwright metrics page`, `review`, `quality-gate` | commands | `scripts/evidence_page.py`, `reviewer.py`, `quality_gate.py`, under the command's name |
  | `ci`, `enroll`, `session`, `gateway`, `operator` | `ci baseline/observe/collect`, `enroll`, `session`, `gateway`, `factory agent/mcp` | commands | their scripts, as 1.40.70 runs them |

  `millwright engine` reports the stage, the groups and the entry points this build has on.

The three scripts behind the new local commands are their Python engine again, not thin callers of
the binary: they are what those commands run before their stage and when Python is chosen. The
differentials compare the binary with them (`tests/test_*_engines.py`).

A file named after a module goes with that module's group, and so do the tests at the end of a module's
file (`#[cfg(test)] mod tests`): landing.py strips them from the trees before that group. A group can
also bring the tests of another file (`tests` in landing.json): the pylib tests whose vectors are large
come with the group that uses them (toml with delivery, fnmatch with quality, tarfile with operations).
Any other file is listed in landing.json. Nothing in `.github/`, `tests/engine_switch.rs`, the
differentials or docs/changelog.json depends on the stage by hand: each release's Checks reads the
stage (below), and its changelog entry names the groups landing.py prints for it.

## Declining, and never doing anything twice

`dispatch` checks `ops::served(op)` at the start: the owner and, transitively, every operation its
owner declares in `calls`. Those lists are incomplete on purpose (`work`, `agents` and
`worker_transfer` declare none, and library code calls operations too), so an operation served at the
start can reach, partway, one whose group is off. Then:

- `lib::call`, and the `needs()` and `run_ported()` guards, return a fallback before the effect.
- **Any fallback after the request committed fails closed**, whatever its kind: the reply is
  `fallback_after_effect` (`routed_after_effect` for a routed change), and Python never runs it
  again. Before a commit the request goes to Python whole, as before.
- The decline codes tell these apart in the fallback record: `staged` (the operation, or one it
  declares, has an owner whose group is off), `held` (reached partway), `unported` (no owner at all),
  `pending`, `inexact`, `routed_MODULE`, `restricted`, `python_only`, `timer`, `store_*`.

Effects outside the database before a fallback are not covered by the commit check. The guards exist for
those paths, and the stage runs below show whether any request falls back partway (`held`) in the
configuration a release ships.

## The escape hatch

`millwright engine --set python` writes `HOME.engine.json` beside the home (docs/engine.md). Every entry
point above reads it each time it runs: the controller service at each request, so it needs no restart
and no update. `--set rust` returns to the default, `millwright engine` shows the choice, and a setting
that is not private or not understood reads as Python. `MW_ENGINE=python` does the same for one process.
It ships in the foundation, so it exists before anything runs in Rust. `tests/engine_switch.rs` covers
it for the controller, the service, `embed` and the local commands.

## Checks for every stage

Every Checks run builds and tests each stage the tree carries, in parallel (`stages` in
`.github/workflows/checks.yml`, `engine-rs/tools/stages.py`). On `rust/scripts` that is all nine; in
release N it is stages 1 to N. For each stage:

- every shadow fixture of every module (`engine-rs/shadow`). mw-shadow fails an owned operation that
  the stage serves but Rust handed to Python, and one served before its stage. It prints what Rust
  served and each decline by code, so the served lists below are checked against a run, not only
  derived;
- the binary's `engine_switch` tests, whose expectations follow the stage, and from the commands
  stage on `preview_tunnel`, which compares the tunnel's Rust with Python;
- the Python differentials (`tests/test_*_engines.py`, `checkout_ci_collect_engines`) of each entry
  point the stage switches on, and in every stage those of `metrics page`, `review` and `quality-gate`:
  before their stage these new commands run the scripts they replace, which is what their
  differentials compare the binary with (`entries_on` in tests/helper.py asks the binary what is on).
  A release's own tree carries only the differentials of what it switches on, since the installed
  suite runs every test file it has: the others assert what the Rust does. stages.py fails a release's
  tree that carries one early;
- each entry point the stage leaves off, against the published binary with stub `python3` and `ssh`:
  the same output and exit status, the same arguments, input and umask handed to Python, the same files,
  and no record. The stub exits 1 or 2 in some invocations, so a changed exit status shows.
  An older command that is off has no Rust to compare, so this is its check, with real arguments as
  well as `--help`;
- in the operations stage, an archive made by that stage restored by the stage before, and the reverse.

"Cut from a green commit" therefore covers the configuration each release actually ships.

**What it costs.** Checks runs the stages as parallel jobs on hosted runners, two shadow modules at
once (`MW_STAGE_JOBS`). In run 53261655256 the rest of Checks was done after 7 minutes; the nine stage
jobs took 20 to 49 minutes each, nearly all of it the 156 shadow fixtures, and the earlier stages
longest, because more requests go to Python there. So the stages add about **45 minutes** to a Checks
run on `rust/scripts` (`Build and smoke test` waits for the slowest stage) and about **5 runner-hours**
(298 minutes). On t3os-1, one module at a time with 2 build jobs, one stage takes about 90 minutes.
A landing PR carries stages 1 to N, so release N adds the time of its slowest stage, the first.

The jobs run only for branches named `rust/...`, `landing/...` or `all-tests/rust-...` and for pull
requests from `rust/` and `landing/` branches. `stage-list` runs for every change, in seconds, and
says whether they run (`run`); the stage jobs follow it. `Build and smoke test`, one of main's two
required checks, needs every job, `stage-list` included, to pass. It accepts skipped stage jobs only
where `stage-list` passed and said they do not run, and on the Rust branches a failed, cancelled or
skipped stage fails it. `.github/test_verify_needs.py` tests that rule in every Checks run. So the
stages never slow an ordinary pull request, and landing PRs are opened from `landing/N-GROUP`
branches. The jobs go with the Python engine (#234 step 6).

## The releases

<!-- landing.py: table -->
Sizes are MiB of the request previous.py sends, measured at 4daa68486b7f against d887de147eac and main d887de147eac.

| # | Stage | Over the release before | Over the one before that | Files | Entry points switched on | Operations served from here |
|---|---|---|---|---|---|---|
| 1 | foundation | 7.11 | 7.11 | 261 | – | 0 |
| 2 | platform | 1.47 | 8.57 | 56 | controller, embed | 27 |
| 3 | delivery | 5.45 | 6.92 | 106 | – | 51 |
| 4 | economy | 2.63 | 8.08 | 75 | – | 73 |
| 5 | quality | 6.09 | 8.71 | 128 | – | 77 |
| 6 | commands | 0.18 | 6.27 | 9 | tunnel, metrics_page, review, quality_gate, ci, enroll, session, gateway, operator | 0 |
| 7 | work | 1.13 | 1.31 | 55 | – | 43 |
| 8 | operations | 7.31 | 8.44 | 73 | – | 24 |
| 9 | guardrail_look | 0.00 | 7.31 | 1 | – | 0 |
<!-- /landing.py -->

guardrail_look is measured again when its port is done.

Operations that no release serves in Rust, with the reason (landing.json `unowned`):
- `lanes.*` (10 operations): delivery lanes (engine/lanes.py, lane_policy.py, lane_inventory.py). A
  reader 5 home has them, and Rust hands all its requests to Python. Their port is #234 step 5, and it
  lands with release 9.
- `guardrail.history`, `guardrail.look`, `guardrail.record` and `guardrail.watch`: release 9.

### 1. Foundation

**Contents:** the workspace, mw-core, mw-store, mw-shadow and mw-oracle; pylib and `py`, with the text
vectors; the twin kit and the shadow runner; `tools/` with pin-sources, landing, stages and notices;
`tests/sources.rs`, `ported.json` and `routed.json`; PORTING.md, LANDING.md, landing.json and the stage;
THIRD_PARTY.md, with the notices of every package the binary links;
all engine code, without its tests; all of `src/`; the engine setting and docs/engine.md; the
differentials of `metrics page`, `review` and `quality-gate`; the docs and README that name the new local commands; Checks with
the stage runs.

**For operators:** nothing changes. Every request, `embed` and `--host ALIAS preview` run on Python
exactly as in 1.40.70, with nothing recorded. The new commands `metrics page`, `review` and
`quality-gate` run the scripts they will replace. `millwright engine` exists and says that this release
runs everything on Python.

<!-- landing.py: ops foundation -->
**Operations served:** none.
<!-- /landing.py -->

### 2. Platform

**For operators:** the controller and `embed` run Rust. Rust serves the operations below with the same
answers and stored bytes, and hands the others to Python before any effect, with a line in the private
fallback record. `millwright engine --set python` sends everything back to Python at once.

<!-- landing.py: ops platform -->
**Operations served:** `access.grant`, `access.revoke`, `audit.verify`, `capability.bind`, `capability.inventory`, `capability.observe`, `evidence`, `help`, `list`, `logs`, `outside.allow`, `outside.ask`, `outside.list`, `outside.open`, `outside.projects`, `outside.revoke`, `outside.tickets`, `platform.notes`, `preview`, `profile.inspect`, `profile.probe`, `profile.put`, `record`, `shell.clone`, `workspace.list`, `workspace.recover`, `workspace.storage`.
Owned here, but always Python's (`Decline::PythonOnly`): `worker.capacity`, `worker.chunk`.
Owned here, but only restricted workers send them, so Python serves them: `worker.checkout`, `worker.heartbeat`, `worker.pull`, `worker.return`.
<!-- /landing.py -->

**Depends on:** the foundation.

### 3. Delivery

**For operators:** checks, environments, execution, git, releases and reviews. The `github.*`
operations whose owner records metrics wait for release 4, and `git.connect`, `git.fetch` and
`git.publish` for release 7.

<!-- landing.py: ops delivery -->
**Operations served:** `check.baseline`, `check.edit`, `check.exception`, `check.plan`, `check.post_deploy`, `check.run`, `check.show`, `environment.attest`, `environment.native`, `environment.plan`, `environment.prepare`, `environment.reset`, `environment.stop`, `execution.compare`, `execution.configure`, `execution.plan`, `execution.sandbox`, `git.commit`, `git.land`, `git.pr`, `git.prepare`, `git.prune`, `github.disable`, `github.inventory`, `github.setup`, `github.status`, `notes.compensate`, `notes.draft`, `notes.feed`, `notes.publish`, `operation.plan`, `project.extend`, `release.cancel_unsent`, `release.correct`, `release.entitle`, `release.gateway`, `release.history`, `release.list`, `release.observe`, `release.preview`, `release.readback`, `release.reconcile`, `release.request`, `release.revoke`, `release.rollback`, `release.run`, `release.stop`, `review.record`, `review.request`, `review.status`, `schema.evolve`.
<!-- /landing.py -->

**Depends on:** the foundation. `github_actions` calls metrics (release 4); `publication` calls
quality and work (release 7).

### 4. Economy

**For operators:** cost, capacity, diagnostics, experiments, learning, metrics and routing, and the
`github.*` operations that record metrics. The `effort.*` operations wait for release 5, because they
call `handoff.note`. Some requests here reach an operation of a later release partway: `learning.scan`
with a due lesson reaches `ticket.submit` (release 7) through `maintain` and `discover_reviews`. Such a
request goes to Python before any effect (`held`), or fails closed after one; the stage run shows which.

<!-- landing.py: ops economy -->
**Operations served:** `capacity.import`, `capacity.measure`, `capacity.sample`, `capacity.set`, `cost.list`, `cost.policy`, `cost.results`, `cost.routes`, `cost.usage`, `diagnostic.capture`, `diagnostic.export`, `diagnostic.followup`, `diagnostic.replay`, `experiment.evaluate`, `experiment.expose`, `experiment.reverse`, `experiment.start`, `github.attempt`, `github.checks`, `github.comment`, `github.delivery`, `github.issue`, `github.merge`, `github.observe`, `github.report`, `github.reports`, `learning.add`, `learning.approve`, `learning.compare`, `learning.drift`, `learning.export`, `learning.identity`, `learning.pin`, `learning.propose`, `learning.publisher`, `learning.qualify`, `learning.receive`, `learning.register`, `learning.report`, `learning.run`, `learning.scan`, `learning.sharing`, `learning.status`, `learning.trust`, `metrics.allocate`, `metrics.catalog`, `metrics.compare`, `metrics.deployment`, `metrics.explain`, `metrics.export`, `metrics.history`, `metrics.identity`, `metrics.import`, `metrics.intervals`, `metrics.otlp`, `metrics.query`, `metrics.reconcile`, `metrics.record`, `metrics.scan`, `metrics.score`, `metrics.share`, `metrics.status`, `metrics.stops`, `metrics.timeline`, `metrics.trust`, `objective.record`, `objective.result`, `objective.set`, `quote`, `reproduce`, `routing.fit`, `routing.score`, `routing.study`.
<!-- /landing.py -->

**Depends on:** delivery.

### 5. Quality

**For operators:** assurance, checks, decisions, feedback, guardrails (not the look), guidance,
improvement, intake, intent, missions, the ontology, projects and quality.

<!-- landing.py: ops quality -->
**Operations served:** `assurance.configure`, `assurance.plan`, `check.calibration`, `check.debt`, `check.periodic`, `check.predict`, `claim.record`, `context`, `decision.answer`, `decision.ask`, `decision.revise`, `discover`, `effort.abandon`, `effort.advance`, `effort.report`, `effort.resume`, `effort.start`, `feedback.plan`, `feedback.report`, `feedback.usage`, `friction.review`, `guardrail.assess`, `guardrail.choose`, `guardrail.correct`, `guidance.audit`, `guidance.selection`, `handoff.note`, `handoff.packet`, `improvement.next`, `improvement.plan`, `improvement.run`, `improvement.withdraw`, `intake.answer`, `intake.attempt`, `intake.begin`, `intake.compare`, `intake.finish`, `intake.grade`, `intake.note`, `intake.past`, `intake.propose`, `intake.repair`, `intake.settle`, `intake.sheet`, `intake.status`, `intake.tasks`, `intent.inspect`, `intent.reconcile`, `mission.portfolio`, `mission.retire`, `mission.scan`, `mission.set`, `mission.status`, `ontology.ask`, `ontology.impact`, `ontology.index`, `ontology.put`, `ontology.rebuild`, `ontology.search`, `ontology.validate`, `prd.coverage`, `prd.put`, `product.discover`, `project.adopt`, `project.create`, `project.inventory`, `project.policy`, `project.refresh`, `quality.evaluate`, `quality.guardrails`, `quality.inventory`, `quality.packs`, `quality.prove`, `quality.restore`, `quality.retire`, `quality.review`, `quality.scan`.
<!-- /landing.py -->

**Depends on:** platform (`knowledge` calls `audit.verify`) and economy (`effort.*`, owned by
`prospective`).

### 6. Commands

**For operators:** `--host ALIAS preview`'s tunnel, `metrics page`, `review`, `quality-gate`,
`ci observe`, `ci baseline`, `ci collect`, `enroll`, `session`, `gateway` and `factory agent`/`mcp` run
in the same process instead of starting Python. Each hands a command line it cannot reproduce to its
script, before any effect. `ci history` stays a script until `scripts/ci_history.py` is ported.

This release changes the stage and adds the tests that run only against the Rust of these commands:
`tests/preview_tunnel.rs` and the differentials of `ci`, `ci collect`, `enroll`, `session`, `gateway`
and `factory agent`. Their code and docs came with the foundation. In every stage before it, the new
commands' differentials compared the binary with their scripts, and each older command's hand-off to its
script was compared with the published binary's. Its Checks runs every differential against the Rust.

<!-- landing.py: ops commands -->
**Operations served:** none.
<!-- /landing.py -->

**Depends on:** library code from platform, delivery, economy, quality and operations, which the
differentials cover.

### 7. Work

**For operators:** the factory's core: `status`, `dispatch`, `run`, `ticket.*`, `claim`, `commission`
and `integrations.*`. `git.connect`, `git.fetch` and `git.publish` go live here. A ticket whose
guardrails are looked at stays on Python until release 9. The service poll (`tick`) stays Python's in
every release (`Decline::Timer`).

<!-- landing.py: ops work -->
**Operations served:** `callback`, `chat.notify`, `chat.receive`, `claim`, `commission`, `configure`, `dispatch`, `doctor`, `effects.reconcile`, `explain`, `export`, `foreman`, `git.connect`, `git.fetch`, `git.publish`, `history`, `integrations.configure`, `integrations.discover`, `integrations.handoff`, `integrations.plan`, `integrations.remove`, `integrations.send`, `integrations.status`, `integrations.sync`, `integrations.test`, `pause`, `recover`, `resume`, `run`, `signals.accept`, `signals.batch`, `signals.local`, `start.set`, `start.show`, `status`, `suspend`, `ticket.cancel`, `ticket.hold`, `ticket.refine`, `ticket.reject`, `ticket.revise`, `ticket.submit`, `ticket.timeline`.
Owned here, but always Python's (`Decline::PythonOnly`): `tick`.
<!-- /landing.py -->

**Depends on:** delivery (`publication`) and quality (`ontology.index`).

### 8. Operations

**For operators:** backup, restore, archive, credentials, health's settings, provisioning, migration and
the update and rollback requests. `update`, `platform.rollback` and `platform.status` are thin wrappers
around `scripts/release.py` in Rust as well: installing and rolling back stay Python's in every
release. The first risk in Rust here is `backup` and `restore`, so this stage's Checks restores its
archive with release 7 and release 7's with it. `doctor` (release 7) reaches `preflight` and `health`,
and falls back until here.

<!-- landing.py: ops operations -->
**Operations served:** `archive`, `backup`, `backup.receipt`, `backup.staged`, `credential.grant`, `credential.revoke`, `credential.use`, `health.configure`, `health.refresh`, `invite`, `join`, `migration.callback`, `offboard`, `platform.rollback`, `platform.status`, `preflight`, `project.migrate`, `provision`, `restore`, `restore.checked`, `schedule.record`, `update`, `worker.reach`, `worker.revoke`.
Owned here, but always Python's (`Decline::PythonOnly`): `health`.
<!-- /landing.py -->

**Depends on:** platform (`audit.verify`).

### 9. guardrail_look, check_history and the lanes

**For operators:** a ticket whose guardrails are looked at runs on Rust. `routed.json` becomes empty. This release carries the ports of
engine/guardrail_look.py, engine/check_history.py and the lanes (engine/lanes.py, lane_policy.py,
lane_inventory.py), with their vectors, shadows and differentials. Its size is measured when the ports
are done; with release 8 it must stay under 10 MiB, which leaves about 2.6 MiB.

<!-- landing.py: ops guardrail_look -->
**Operations served:** none.
<!-- /landing.py -->

**Depends on:** all before.

## Code that runs before its tests land

A served operation calls library code in modules whose groups come later, so for a few releases some
code runs whose own unit vectors are not yet in the package. Carrying every vector a served path reaches
would ship almost all of them in release 2, because of the cycle. Instead:

- **Each release is cut from a branch commit whose full Checks passed**, apart from the take-in step
  that the series exists for. That run has every vector and differential, and the stage runs for every
  partial configuration. The cut copies code byte for byte from that commit.
- **The stage runs** compare the configuration a release ships with Python, on every shadow fixture,
  including the fallbacks while OWNERS is partial.
- **Going back** is `millwright engine --set python`, at any time, or the previous version.

## Open before a release

What has to be done before the release that needs it is cut. Remove an entry when it is done, with
the evidence in its pull request.

- **Before release 2 (platform), which serves `machine_room`:** the macOS path of
  `machine_room.service` and `renewal` is covered only by Rust unit tests with Python's inputs
  (`machine_room.rs`), not by a two-engine twin: Python's tests patch `sys.platform` and
  `subprocess`, which a Linux runner cannot give Rust. Run that twin on a Mac, with a real
  throwaway service as test_machine_room's `test_the_limit_is_seen_from_where_the_controller_runs`
  does, and compare both engines' `health` machine reports.
- **Before release 2 (platform):** a test that reaches `fallback_after_effect` (`dispatch` in
  `mw-engine/src/lib.rs`): an operation that commits and then hands over to Python has to fail
  instead of running twice.

## Cutting a release

1. Merge main into `rust/scripts`, port what changed, and wait for a green Checks run with every stage.
2. Run `landing.py PUBLISHED MAIN --take-in BINARY` with the published release installed, and take the
   release's commit. It must pass the size limit and the take-in.
3. Check out that commit's tree on top of main, with no hand changes: the stage file is already set.
   Add the changelog entry for the groups it switches on.
4. Build, lint and test it: fmt, clippy, `cargo test`, pin-sources and `stages.py run` for its stage.
5. Open the release's PR.

The last release's tree is the branch's tree. The tool's last line shows what it leaves out of the
branch: only main's own changes since the published version.

A main change to a ported Python file still has to be ported before the next cut: pin-sources fails
otherwise. Every release carries every pin, because it carries all the code.
