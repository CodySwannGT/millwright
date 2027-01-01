# Git, verification and delivery

See [delivery lanes](delivery-lanes.md) to approve independent branches and track required follow-up changes across them.

## Trust and setup

Use a private Docker engine with an unprivileged user, current Git, OpenSSL 3, Python, Node and Chromium. Docker Desktop on Apple silicon runs workloads inside its Linux VM. On Linux, use a dedicated disposable VM per trust domain for equivalent separation. A worktree alone does not isolate code. Keep release keys, browser profiles, the daemon and the controller account away from workers. Host checks parse source and invoke trusted programs. Docker workloads have no inherited credentials, network, host filesystem writes or daemon access. The browser uses Chromium sandboxing and request interception. Never mount production data in a candidate.

Preload the default Python image and browser before disconnecting.

For the integrated delivery UI check, the Linux controller can select Playwright's stable Chrome channel by setting `MW_CHECK_CHROME_SHA256` to the lowercase SHA-256 digest of its trusted `/opt/google/chrome/chrome` executable. Record that digest outside the project before running checkout code. Use a dedicated runner with an operator-controlled browser. The controller records the executable in the proof inputs, keeps Chromium sandboxing enabled and checks its identity before and after rendering. An absent or changed installation fails the check. Leave the variable unset for the bundled Chromium default. Project and ticket fields cannot set this option. Other browser exercises still use bundled Chromium.

On Linux the controller starts its browser without D-Bus, because messages about starting containers can crash a browser that is not ready yet. The browser also uses its own software drawing instead of the machine's Vulkan graphics drivers, because a faulty driver can slow it down so much that a check may run out of time. A browser that still crashes fails the check, and the error names the signal. Millwright does not try again by itself.

```sh
docker pull python@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
npx playwright install chromium --only-shell
PYTHONPATH=tests python3 -m unittest -v test_delivery test_benchmark
```

## Qualify an enrolled project

Once an owner has registered local checks, run them against the current branch tips in the controller’s private mirrors. Confirm the returned pins match the intended upstream revision. This operation never fetches upstream changes.

```sh
millwright check baseline --project site > baseline.json
jq -e '.ok and .result.passed' baseline.json
jq '.result | {pins, image, omitted, finding_count, tests}' baseline.json
```

Inspect the cases and elapsed time to decide which checks earn their cost. A successful request can return a failed baseline. The controller records a `check_baseline` with the policy digest, verifier inputs, source pins, file count, findings and local check results. It rejects a changed project revision or head during the run. Remote checks, browser journeys, product outcomes and deployment stay outside this observation. No ticket, dispatch, candidate, reusable release proof or delivery credit results from a baseline.

Defaults work for small projects. When a measured workload needs more room, set the following fields on its project policy. Use `project.policy` with the expected revision and the complete policy. Keep enough memory available for the controller and concurrent work.

| Field | Default | Scope |
| --- | --- | --- |
| `source_mib` | 96 | Combined source must be below this many MiB, up to 512. The 20,000 file ceiling and separate worker transport limits still apply. |
| `max_file_bytes` | 8388608 | Static scan threshold for each file. |
| `check_memory_mib` | 512 | Container RAM for a local check, from 6 to 3072 MiB. |
| `check_scratch_mib` | 196 | Temporary filesystem inside that RAM limit. Include the extracted source. |
| `check_scratch_exec` | false | Enable only for suites that execute generated helpers. This allows execution on the check’s temporary filesystem. Networking, capabilities and writable host access remain disabled. |

For a tracked private file that must stay outside the inputs, an owner may set `omit_private` to a map from exact repo-qualified paths to their Git blob IDs. For example, obtain the ID for `src/.env.stage` with `git -C src rev-parse HEAD:.env.stage` at the reviewed commit. Only filenames already classified as private qualify. A changed or missing blob stops verification until the owner reviews the policy. Other private files still fail the scan.

Omissions apply to newly prepared worktrees and packaged source, including candidate checks. They do not erase Git history, protect a mirror from someone with Git access or clean up an existing worktree. Keep mirrors private. Rotate exposed credentials and remove them from version control at the source. A check that needs omitted inputs requires a separate, authorized way to test that behavior.

## Release the current revision

Use `release.request` when the desired code is already in the private mirrors. An owner can queue the exact set of current commits without creating a worktree, starting a coding agent, or advancing any Git refs. Each delivery still goes through the regular ticket, admission, verification, integration, signing, and target checks. Ordinary implementation tickets still require a change.

If the project has a primary tracker, sync it before admission. The route must be active and its complete snapshot no more than five minutes old. The owner’s release request supplies the reviewed pins, so you can deliver those revisions without opening an issue. A regular ticket still needs its issue link.

First inspect the enrolled policy and the pins from the baseline above. Compare each commit with its intended source. Review the checks, private file exclusions, and delivery target. A configured remote verifier or deployment target can have external effects. The generic local target installs a signed source archive on the controller. It does not publish a website. A receipt for that archive proves only the local delivery.

```sh
millwright record '{"kind":"project","id":"site"}' | jq '.result | {rev,branch,policy}'
jq '.result | {project,revision,pins,passed,omitted}' baseline.json
```

After approval, use the reviewed project revision and complete pin map. This example assumes manual dispatch. On an autonomous controller an eligible ticket may run as soon as it is submitted.

```sh
set -eu
jq -e '.ok and .result.passed and .result.project == "site"' baseline.json >/dev/null
request=$(jq -ce '.result | {project,expected:.revision,pins,id:"SHIP-1",authorized:true}' baseline.json)
millwright release request "$request" | jq -e '.ok and .result.id == "SHIP-1"'
millwright explain --ticket SHIP-1
millwright run --ticket SHIP-1 > delivery.json
jq '.result | {state,cause,candidate,release}' delivery.json
release=$(jq -er 'select(.ok and .result.state == "completed") | .result.release' delivery.json) &&
  millwright release readback --release "$release"
```

For ordinary pinned releases the baseline is optional and supplies no release proof. The request requires the owner, explicit authorization, current project revision and exact full commit IDs for all repositories. If a head or the policy changes, inspect the new inputs and submit a new request with a new ID. Holds and ordinary budget, dependency and evidence checks apply. To recover after a lost response, inspect the ticket and `release list` before retrying. Keep the request ID stable. Release metadata does not invent a customer-facing change for unmodified source.

### Archive externally landed commits

A fetch or a protected PR leaves the serving release unchanged. If Git history has advanced outside the local delivery record, an ordinary release still stops with `untracked_commit`. A controller owner can accept the exact intervening history for a **local source archive**. This operation never pushes code, updates a website or gives the factory credit for an external deployment.

Fetch every repository through its enrolled remote. Run `check baseline` against the current policy and inspect all results. The baseline must pass every registered command. Use its ID for a read-only preview.

```sh
baseline=$(jq -er 'select(.ok and .result.passed) | .result.id' baseline.json)
millwright release history --project site --baseline "$baseline" > review.json
jq -e 'select(.ok) | .result' review.json
```

The preview compares these commits with the serving release. Nobody checked them, so it stops with `broken_source` if they brought in a leftover merge mark or a file nobody can read, and names the file and line. Correct that outside, or name the files that are meant to be that way, such as a broken example for a test:

```sh
millwright release history "$(jq -nc --arg b "$baseline" '{project:"site",baseline:$b,accept:["src/tests/broken.py"]}')" > review.json
```

What you accept is listed under `accepted` and is part of what you approve. What was already in the serving release does not stop it.

Compare the previous release or initial inventory, repository bindings, complete commit lists, intended tips, file exclusions and verification evidence. Inspect the actual diffs before authorizing. If approved, pass the returned `history` object unchanged. A primary queue requires a fresh sync throughout delivery.

```sh
request=$(jq -ce 'select(.ok) | .result |
  {project,expected:.revision,pins,history,id:"ARCHIVE-1",authorized:true}' review.json)
millwright release request "$request"
```

Follow the same dispatch and signed readback steps as above. Inspect `manifest.reconciliation.archive` for the reviewed commits, sources and measurement digest. The candidate earns its own verification. Changes to the binding, pins, measured inputs, policy or prior release invalidate the plan. Remote targets, web runtimes, external verification, announcement destinations and reduced checkouts are excluded. Locally landed changes still require ordinary delivery before accepting an external range.

## Ordinary operation

Use `project.create` for the synthetic appointments service. Adoption clones committed state to private bare mirrors. Only these mirrors receive ref updates. Use `run` for unattended work. For interactive inspection, `claim` returns an attempt ID. Supply it with the ticket ID to `git.prepare`, edit only authorized paths in the returned worktrees, then use `check.edit` and `git.commit`. Each candidate binds the complete set of repo heads. Pass its ID as `candidate` to `check.run`, `git.land`, `git.pr` and `release.run` in that order. The ordinary orchestrator owns ticket transitions and lease settlement. Lower-level operations leave the claim under caller control. A failure preserves the worktree. A new candidate supersedes the old one. Repeated safe landing resumes an interrupted multi-repo advancement. A changed base requires replanning.

Use `git.prune` after the ticket closes and the attempt settles. It returns `unmerged` until the candidate has landed. A hold, active delivery or locked checkout returns `workspace_busy`. It checks all repositories before removing any checkout and refuses unique, ignored or stashed work.

After an interruption, read the workspace by attempt ID. If `removed` is true, cleanup is complete. If `pruning` is present, inspect the remaining branches and checkouts. Once any conflicts are resolved, submit `git.prune` again for that attempt with a fresh request ID. It rechecks the remaining work before continuing. Finish an interrupted removal before making the next backup. A missing checkout without a recorded cleanup still needs separate recovery.

The project policy sets an ordered `landing_order` for compatible commits. A change breaking clients during partial integration belongs behind a compatible expansion or feature flag. The local proof covers all pinned repos together. It cannot guarantee arbitrary intermediate combinations. `check.plan` and `check.show` expose executor configuration and observations. Each `proof` is candidate-specific. Authenticated storage, clean execution, ticket intent, artifact integrity, source, evaluator, registered commands and policy determine applicability. Exact repeated successful checks reuse proof, while `fresh:true` re-executes the portfolio. Failed evidence remains in verification history.

Register project-specific checks at adoption. An example non-product policy follows.

```json
{
  "landing_order":["api","client"],
  "required":["contract"],
  "checks":[{"id":"contract","cwd":"api","argv":["python3","-m","unittest","-v"],"cases":["test_wire"],"minimum":1}],
  "forbidden_imports":{"api/domain/":["requests"]},
  "banned_licenses":["UNLICENSED"],
  "banned_packages":["retired-package"]
}
```

Required unittest cases must detect a fault in the exercised behavior. See [test effectiveness](test-effectiveness.md) for the control, limits and reproduction steps. A green exit without verified cases is inconclusive. Local case credit uses the Python unittest result driver or a registered Python inline assertion or import probe. Other command output is diagnostic only. Register a signed external verifier for other frameworks. An explicitly ordered landing checks intermediate pins with registered compatibility commands. Use `compatibility:false` for checks meaningful only on the final combination. When an interaction fails, the verifier probes each component against its original peers for bounded batches. Candidate-controlled output is supplementary evidence. Keep decisive scenarios outside candidate control. Supply a pinned `image` containing /bin/sh and tar for other stacks. `static_only:true` deliberately selects static checks on non-product inputs. This cannot establish runtime correctness. Checks include Python syntax, some type and import constraints, formatting, private material, size, and configured dependency controls. Lockfile inventories cover npm v2+, Cargo.lock and simple Python requirements pins. Configure dependency_pins by package with version and optional checksum, license_inventory by name@version for Cargo or Python, and advisories as a list of denied name@version values. An allowed_licenses list rejects unknown licenses. exact_dependencies rejects unpinned requirements.txt entries. Checksum policy compares lock metadata. It does not download packages. These focused static checks cannot replace a complete type checker or vulnerability feed. Run additional pinned tools by registered argv. Refuse deployment when a required executor is absent.

An attempt suspended during a check records an interrupted, non-passing run. A late verifier cannot overwrite it. Refresh the stale input or resolve the hold before retrying through normal admission. For older unfinished checks, explicit `recover` can reconcile a suspended local attempt when the driver has exited and the ticket still identifies the same candidate and attempt. A live driver or ambiguous ownership leaves the check untouched.

### A check that can never pass

Some checks cannot pass, whatever a change does, because no case is ever seen:

- The check names no `cases` and no `minimum`.
- Its command is neither `python3 -m unittest` nor a program given to `python3 -c`. `npm test`, `sh check.sh` and `python3 check.py` are examples. Such a check can run elsewhere and [report its verdict](#independent-service-contracts).

`project.adopt` and `project.policy` name these checks in their answer under `never_pass`, each with what to do. The readiness report (`mission.status`) and `health` name them too. That is no alert, because the factory itself is well. Nothing is refused, and a check that is not named can still fail for other reasons.

A ticket spends one try on such a check at most. Then it waits with `check_never_passes` and keeps its finished change. `explain` and the comment on the issue name the check. Once the policy is corrected, the ticket goes on by itself. It needs no agent again, unless the ticket or a rule has changed since. If anything else is wrong with the change as well, the agent goes on as usual.

Going back to a version that does not know this: these tickets wait there until somebody changes them with `ticket.revise`.

### What was wrong before the ticket

Before any check of yours runs, the factory looks at the whole source itself. It does not hold a ticket to what was there before:

| Finding | There before | New |
|---|---|---|
| `format`, `conflict`, `type` | Stays visible, does not count. A line that only moved is still the old one, a copy is new | Stops the ticket |
| `syntax`, `manifest` (a file nobody can read) | Does not count as long as nobody changes the file | Stops the ticket |
| `credentials`, `size`, and what your policy names, such as `advisories` or `forbidden_imports` | Stops every ticket | Stops the ticket |

If the policy names anything about dependencies, a `manifest` nobody can read stops every ticket too. So does a Python file nobody can read in a folder that `forbidden_imports` names. If a ticket corrects an old line and writes the same one elsewhere in that file, there are no more of them than before, and it passes. Old findings are under `inherited`, in the result of `check.edit` and in each verification: the first 40, and how many there are under `inherited_count`. `check.baseline` lists the first 40 of all findings under `findings`, with their number under `finding_count`. `stops` counts those that would stop a ticket.

## Independent product review

For local feedback call `check.edit` with the attempt ID and a `stage` of `edit`, `staged` or `push`. These scan the working files, Git index or committed HEAD respectively. None dispatch remote jobs. Review inherited agent settings, repository hooks, client entry points and CI workflows in `check.plan`. Register additional customer-facing entry points in `policy.client_entries`. An inherited client without local browser verification needs an independent signed check for its version control and history.

A nested HTML file can be an input to an offline tool, such as a frame renderer. After reviewing that use, the project owner can record it in `policy.non_client_entries`. Map each exact qualified path such as `media/frames/index.html` to `{"tree":"<Git tree ID>","reason":"Offline frame input for a video"}`. Read the enclosing directory ID with `git rev-parse <reviewed-commit>:frames` in that repository. Millwright still supplies and tests the file and shows the classification among the controls. Removing the file or changing anything in that directory requires a fresh review. Explicit client registrations always require verification. Root pages and native clients are ineligible.

The plan inspects committed paths at each repository root, including `.claude/settings.json`, `.codex/config.toml`, `.codex/hooks.json`, `.agents/hooks.json`, `.cursor/hooks.json` and JSON files directly under `.github/hooks/`. A `pinned`, `not invoked` entry records the file at the candidate revision. It makes no claim about its contents, nested projects, installed plugins, machine settings or which hooks actually ran. Millwright installs no hooks during [embedding](embedded.md). Test a required outcome independently against the candidate.

This inventory is advisory by default. If you already use `policy.strict_controls`, review newly detected paths on upgrade. Unrecognized paths produce `control_conflict`. Listing an exact path in `policy.known_controls` acknowledges its presence without running or approving its contents.

By default a registered command receives the full candidate. When the complete input set is known, add e.g. `"components":["api","shared"]` to that check. Its isolated archive contains every tracked file in those components. The working directory must be the root or an included component. Exact successful records from this controller and project can be reused across candidates. Reuse includes the component bytes, modes, command, policy, toolchain and effective controls in its key. Keep a full integration check for behavior across components and compare results with `fresh:true`. Review `suspect` after a batch failure. Reduction uses the original bases, component trials and the same failing checks. Interacting components can fail together despite passing individually.

A missing or corrupt component log makes the current verification unavailable. A storage failure while sealing logs or reusable results does the same. The controller releases the verification slot and withholds new cache entries. Restore the affected evidence store and run `check.run` with `fresh` set to true before integration.

Use `prd.put` for a versioned product requirement. At adoption or via `project.policy`, register a suite under `prd_checks` keyed by PRD ID. Registration belongs to the controller. Keep expected behavior and exclusion tests outside the edited repositories. Bind each PRD requirement, acceptance claim and exclusion at least once by its exact text. Update the suite revision when governing intent changes. For example, the following policy fragment assumes an installed entry point that reads one JSON document from stdin and returns a single JSON object.

```json
{
  "prd_checks": {
    "sales": {
      "revision": 1,
      "journeys": [
        {
          "id": "place-order",
          "argv": ["python3", "-m", "store.client"],
          "cases": [
            {
              "id": "guest",
              "input": {"member": false, "items": [1, 3, 7]},
              "expect": {"receipt": 11},
              "forbid": ["address"],
              "requirements": ["total", "checkout"],
              "acceptance": ["guest purchase"],
              "exclusions": ["no private data"]
            }
          ]
        }
      ]
    }
  }
}
```

Use a real application interface or a project-specific CLI that invokes it. Set optional `cwd` to a component name. Supply only synthetic inputs. For each case the controller starts a clean, networkless instance of the packaged candidate with all pinned components. The controller compares expected top-level fields by canonical JSON value and checks forbidden keys recursively. Additional output fields are allowed. Include direct assertions such as `"charged": false` when a forbidden outcome cannot be represented by the absence of a key. The reviewer rejects ambiguous JSON, incomplete bindings, missing commands and stale revisions. Application output cannot choose expectations or set the verdict. It remains important to check externally visible effects independently of self-reported fields.

Vary user histories, ordering and boundary conditions through additional cases. Limits are 16 journeys and 32 total cases per PRD, 64 cases per candidate, and 32 KiB per case. The checks establish behavior on those inputs. They cannot establish customer demand. The reviewer stores input and result digests, mismatched field names, forbidden keys and links to evidence. Sensitive returned values stay out of the counterexample.

For an invariant, add `"vary":{"member":[true],"theme":["dark"]}` to a case with `"member":false,"theme":"light"` in its input. The controller checks all four combinations with identical expectations and exclusions. Generated cases count toward the same limits.

`prd.coverage` checks allocation before work. `check.plan` reports `prd_checks` for the current candidate. If required work remains, `check.run` returns `pending_prd` alongside the individual verdict. After successful individual checks, `run` integrates this work without promotion. Use `git.land` with `defer_release:true` for that transition when operating manually. The complete candidate includes the deferred commits and must pass all parent journeys. Previous delivered PRDs are tested again on subsequent releases. Conformance evidence travels with the signed manifest.

Inspect `check.show` and its `prd_reviews` after `prd_conformance`. Behavioral mismatches create a deduplicated linked corrective ticket under the original PRD scope. Follow `corrections` to the ticket and `list` with `kind=counterexample` for evidence and resolution. The new ticket has no implicit authority. A fresh verified candidate can correct the problem within the existing assignment. Activation resolves the counterexample and supersedes an untouched unapproved duplicate repair. Infrastructure faults require diagnosis and do not create a product claim.

Reproduce the two-repository fixture with `PYTHONPATH=tests python3 -B -m unittest -v test_delivery_review`. It checks successful child tests, broken guest checkout, an excluded nested private field, withheld delivery, deduplicated repair and verified recovery.

## Releases

The synthetic application uses a fresh, ephemeral SQLite instance for each test target. `environment.prepare` takes a proven candidate. `environment.reset` replaces the runtime using the exact same bytes. Supply `environment` and `generation` to guard stale requests. Call `environment.stop` afterward. Each server uses port 8025 in a private network namespace. Worktrees and drafts do not travel through reset. A separate driver joins only the server's network namespace. Chromium receives served HTML and script bytes and proxies permitted booking operations through Docker exec. There is no published port.

Release signing uses an instance-local Ed25519 key. `release.list` lists immutable inputs and receipts. `release.readback` checks signature, artifacts and actual runtime. `release.preview` is an owner-only, base64-encoded GET into a private deployment. `release.stop` stops synthetic instances when disposing of test data. It is destructive to ephemeral application state. Generic non-product targets store application.tar, suitable for distribution, and do not start arbitrary source programs.

Projects requiring `millwright.progressive` use [progressive delivery](progressive-delivery.md) for every release with a rollback target. The receiver must explicitly implement the progressive protocol for a remote deployment.

For ordinary `canary:true` tickets, send `release.observe` with release, unique event, healthy, errors, samples, duplicates and p95 milliseconds from an authorized observer. Fewer than 100 samples or missing telemetry pauses advancement. An unhealthy report, duplicate, error rate above 2% or p95 above one second triggers withdrawal and an incident. A later healthy report cannot override withdrawal. `release.rollback` is application recovery, independent of platform rollback. Local canary traffic uses a private serving gateway. For managed local products, run release.gateway with project, subject, output and optional ttl (5–900 seconds). Use the returned url and the private output file as the bearer credential. The HTTP caller cannot set its identity or pick a release. The controller assigns a stable 5% cohort unless policy.pilot_subjects explicitly names the pilot population. During a telemetry pause or after expiry, reads fall back to the active build.

For a signed metrics source, configure `policy.telemetry` with `source`, `credential` and optional `max_age` in seconds (1–3600, default 300). Grant the observer key for action `telemetry:SOURCE`, the same project and authorized caller only. The observer adds source, at (Unix seconds), sequence (strictly increasing positive integer per release), and cohort (current exposure percentage) to the ordinary sample. Sign the canonical JSON array `["millwright.telemetry.v1", instance_uuid, project_id, sample_without_signature]` using HMAC-SHA256 over ASCII-escaped, compact, sorted-key JSON. Supply the lowercase hexadecimal digest as signature. The controller rejects wrong sources, mutations, expired observations, stale sequences, cohort drift and unsigned reports. Without this configuration, the regular local mode trusts the authorized operator as observer.

Use GET /, /health, /index.html, /millwright.js and /notes.json on the loopback listener. Verify X-Millwright-Version and X-Millwright-Release on actual responses. The notes API applies policy.audiences, a map from subject to authorized audience. Other subjects receive public content only. Each request rechecks scope, writer fencing, serving container identity and signed bytes. Use release.revoke with gateway ID to withdraw the credential. Delete its file after use. The ordinary gateway accepts reads only. Disposable managed projects can opt into a synthetic waitlist exercise by setting `synthetic_waitlist:true` and naming `pilot_subjects` in policy. Issue `release.gateway` with `synthetic_booking:true` for each designated pilot. These sessions also accept POST /api/booking with an action and optional generation. The controller assigns a separate practice identity to each subject and a fixed earlier slot. For waitlist canaries in this mode, send `release.observe` with release, event and `from_gateway:true`. Independent observations must include both acceptance and decline following join, offer and delivery retry. This two-outcome check measures local synthetic behavior only.

`schema.evolve` is opt-in with policy.sqlite_migrations for the separate SQLite target at targets/PROJECT/data.sqlite. Give project, table, primary key in key, old and new column, and action. Expand, backfill bounded batches, reconcile, switch reads, then rollback if needed. The adapter mirrors old and new writes during coexistence. Conflicting simultaneous edits abort. Existing NOT NULL or default constraints can require dual-column inserts. Test those constraints before switching. Retire with irreversible=true only after recovery_window seconds. This handles column copies. It cannot compensate arbitrary side effects or infer database semantics.

To use a separate authorized receiver, bind a deploy grant with an exact URL to policy.remote_target with fields origin and credential. Only HTTPS or loopback HTTP works. PUT /releases/ID receives the manifest, signer fingerprint, base64 signature and tar bytes. Provision the trusted public key independently. Require a verifying receiver that atomically installs at most once per Idempotency-Key and supports GET readback returning release, artifact and healthy. GET before PUT handles lost responses. X-Signature is hex HMAC-SHA256 of method, path and hex body SHA-256 joined with newline. For recovery, the controller stores the intended effect and queries GET /rollbacks/EFFECT before attempting PUT. Require the receiver to atomically compare expected against its actual current release and restore the requested prior release and artifact, or deactivate when restore is null. Persist a GET receipt with expected, active, artifact and applied=true. Ambiguous results block recovery until readback succeeds. Remote rollback cannot undo product writes or reverse payments. Never aim test fixtures at live deployments.

### Release an unused local reservation

A decision revision can stop an application between staging and installation. Inspect `release.list`, the suspended ticket and its last attempt. When the cause is `stale_intent` and no installation began, the owner can use `release.rollback` with the pending release ID and a reason. The controller checks the signed inputs, the obsolete decision, the original serving target, the deployment revision and the absence of a target directory. This recovery applies only to local file targets. Remote or container installs, possible writes and uncertain acknowledgements keep their reservation.

Read back `cancelled_before_install: true`, zero exposure, the original active release and no pending release. Repeating the rollback of this reservation returns the original cancellation record. The landed change remains subject to reconciliation. Fully revert any obsolete work in a verified deferred landing before attempting a replacement that depends on the new decision. Keep the suspended ticket and historical proof.

## Release history

Custom copy requires an owner-approved `policy.note_contracts` entry for every audience. Millwright looks up the PRD ID, otherwise the parent ticket ID, otherwise the ticket ID. Supply exact `note.title`, `note.body`, optional `action`, `restriction`, `migration`, `deadline`, and a complete `es` translation if supported. Set the contract’s `audience` explicitly for restricted copy. It defaults to public. List the protected check IDs that verify these facts in `checks`. A contract needs at least one. Choose checks that exercise the stated behavior, including restrictions. The product owner is responsible for that correspondence. The verifier checks the approved wording and actual passing results on the candidate. A generic browser result alone establishes no arbitrary product fact.

A ticket can omit the note and let the factory generate it from the contract. Supplied wording and translations must match exactly. Ticket `note.evidence` adds check requirements and cannot authorize a claim. Unapproved text raises `unapproved_claim`. A missing proof yields `unverified_note`. The older `require_note_contracts` toggle has no effect. When no custom copy or contract applies, the example’s waitlist and checkout notes require the matching integrated journey. The maintenance fallback makes no feature announcement.

[Example policy](../examples/verified-notes.json) binds the `COPY-7` change to a protected assertion on the packaged page and to rendered browser verification. For a disposable installation with the example project dependencies available, run the following from the package root.

```sh
export MW_HOME="$(mktemp -d)/notes"
millwright setup
python3 -c 'import json; print(json.dumps(dict(id="clinic",policy=json.load(open("examples/verified-notes.json")))))' | millwright project.create -
millwright ticket.submit '{"id":"COPY-7","project":"clinic","authorized":true,"title":"Refresh wording","scope":["app/**"],"acceptance":["Use appointment wording"],"verification":{"Use appointment wording":["appointment-heading"]},"edits":["copy.patch"]}'
millwright run '{"ticket":"COPY-7"}'
millwright notes.feed '{"project":"clinic"}'
```

To correct a typo, add the exact alternate copy to `corrections` in the same owner-controlled contract, preserving the original note, audience and check bindings. For an unplanned correction, read the project with `record`, update the complete policy with `project.policy` and its current revision, then call `release.correct` with the release ID, alternate `note`, and current correction revision in `expected` (zero initially). Supply `change` and `audience` for ambiguous entries. Approval alone never edits a published release. The command verifies the signed release, its original evidence and required fields before recording a revision. A check that only passed later cannot support this correction. Readback and rollback of signed releases continue to use their original copy plus any recorded corrections. Updating only note approvals does not change their serving configuration. Candidate verification and promotion remain bound to the entire policy.

Set `note.surface` to `service` for a service-only change. The history records the prior client version when the client is unchanged. For a serving release the owner can call `release.entitle` with `release`, `subject`, `audience` and `expected` (zero for a first grant). Use the returned revision with audience `public` to revoke. This controls history visibility. The application must also enforce product permissions. Supply `language` on drafts and destinations for localized copy. English is the default.

Include `<script src="/millwright.js" defer></script>` in each product page. The application must serve that generated file unchanged. Browser tests require keyboard and pointer access, visible identity, narrow and wide layouts and offline history. In each viewport the check compares the version button with and without its lettering before focusing it. Every character needs a painted pixel with at least 4.5 to 1 contrast against its background, and restoring the text must restore the button image. This catches faded controls and overlapping footers even when clicks pass through. The check records image hashes and the lowest per-character peak contrast. It samples two layouts and cannot establish readability at every scroll position. Ticket scenario selects basic, waitlist or checkout for the example. Ticket design accepts selector, CSS property, light and dark expected values. A public note has title, body, optional es translation and optional audience. Use authorized public text only. Internal claims and evidence stay in the private manifest. Only public entries are bundled. Query `notes.feed` for authorized views, `release.correct` with expected revision for editorial changes, and `notes.draft` to prepare copy. A service update for the running client can appear above the bundled version. The version button continues to identify the loaded release. Browsing or copying a version while the feed loads keeps that version selected and picks up its corrections. An ambiguous feed, another client, an incomplete translation or a missing selection keeps the public snapshot visible with an availability notice.

The live dialog rechecks its same-version audience feed on opening and drops restricted entries on close, page hide or a millwright-audience-change event. Corrections affect the feed immediately and subsequent bundled history. Old offline builds retain their own snapshot.

## Measurements and limits

`test_benchmark` measures full CLI wall time per stage, including process startup. An identical candidate is checked twice in each policy. Full runs bypass reuse. A changed shared module breaks the dependent contract before a repair. Timings use the host clock. Maximum tail is reported because samples are small. CLI child peak RSS follows host getrusage units. Docker VM and browser resource totals are outside this measure. The harness cannot infer a provider bill or real traffic improvements. The probe uses no paid jobs, agents or external targets.

### Independent service contracts

For additional CI, register a zero-charge self-hosted verifier under `policy.remote_checks`. Set `id`, `verifier`, `cases`, `no_charge:true`, `origin` and `credential`. Provision a scoped ci grant at that origin. Each PUT /checks/ID contains only the project, commit set, artifact hash, manifest digest in subject, check ID, verifier and case names. Supply the verifier its own authorized access to pinned inputs. Keep the receiver's signing material outside the tested workload. Contract tests run a loopback protocol receiver, so they establish request and verification behavior only. Local tests independently run real workloads. A missing or green-but-incomplete verdict cannot advance. Set `policy.required` to enforce registration. Set `strict_controls:true` and list known_controls and known_hooks to require acknowledgment of discovered inherited automation. The controller does not run inherited Git hooks.

Set `policy.review.bindings` to map each requirement, exclusion or acceptance string to check IDs, including browser and the HTTP scenario. With require_bindings=true missing mappings fail. The protected list within review names forbidden file globs. Use `check.exception` with a reason and expiry for an unsuccessful candidate. An owner may supply the returned run as `git.land` argument `exception` to integrate under an eligible waiver. This does not advance verification or grant promotion. A fresh passing `check.run` and ordinary `git.land` must clear the exception before release.

External announcements are disabled until explicitly granted. Configure `policy.destinations` by name with exact audience, format, consent_until epoch, origin and credential. Provision an announce grant and call notes.publish with destination, project, format, audience and the current draft ID as draft. The operation recomputes the eligible copy. A correction, changed release, wrong audience or pending rollout prevents stale transmission. PUT /announcements/ID contains only schema, audience, format, draft and text. A receiver owns its consented recipient list.

For an announcement or withdrawal, a failed initial lookup leaves the first send available after the outage hold. The controller records the intent immediately before the PUT. From then on, retrying the same operation can only recover its signed receipt. A missing readback can mean the receiver has yet to expose an accepted message. Even a crash between saving intent and sending may leave the message unresolved. Check the original ID with the receiver before taking further action. Preserve receiver deduplication across restarts and recovery.

Run `millwright mission status --project store` with the project ID and no mission filter. The owner response lists `announcement_readbacks` after an announcement or correction has waited 60 seconds. Each row gives the effect ID, destination alias, recorded start time in Unix seconds, last lookup result and next step. The list is local and read-only. It does not change mission readiness. A filtered mission and the narrower MCP summary omit these records.

A result of `not_observed` means no lookup after recording intent has completed. `absent` means the receiver returned 404. `waiting` means a signed receipt has yet to confirm delivery. `unavailable` and `invalid_receipt` distinguish a failed lookup from a reply that could not be verified. Older records may show `unknown`, and their time can reflect the last recorded attempt. The destination is null if the original alias is missing or falls outside the project ID format. Check the original effect with the receiver. A confirmed send clears the row. A withdrawal correction requires its own review and authorization.

Treat an existing pending announcement as uncertain during an upgrade. Older controllers recorded intent before the initial lookup and can repeat a PUT after a missing readback. If you roll back to an older controller, reconcile outstanding announcements and corrections directly with the receiver before resuming publication.

The two services share the same request MAC as remote deployment. The body of each PUT and GET response must include id, input (hex SHA-256 of the original PUT body), and state. Use sent for an announcement. CI returns subject, verifier and a cases object mapping each actual case to its verdict. Sign every successful response as X-Signature using hex HMAC-SHA256 of RECEIPT, path and hex response SHA-256 joined with newline. GET returns 404 for an unknown ID. A transport or receipt failure opens a 60-second hold for that grant. Never re-run a paid job on ambiguous state.

### Combined releases

After a lost deployment acknowledgement, inspect the suspended ticket and the pending release. For an ordinary staged release in `deployment_uncertain`, the owner can call `release.reconcile` with the release ID. This revalidates current authorization, refs, policy, proofs and the actual target by readback. It never retries an install. Resolve missing or conflicting receipts before proceeding. The managed canary timer uses `policy.canary_seconds` (default 86400, maximum 30 days). Authorized autonomous ticks withdraw expired exposure and clear the flag even if telemetry stops.

An announced release may need a separate correction on withdrawal. Inspect the incident's `announcements` list. If the original destination allowed `corrections:true` and still has consent, the owner can call `notes.compensate` with the withdrawn `release` and original `receipt`. It sends a distinct withdrawal referencing the original announcement with `corrects`. Retries use the same identity. Rollback alone never sends a correction.

To land a verified component and free its assignment while holding delivery, call `git.land` with `defer_release:true`. The next release candidate compares all repository changes since the prior served manifest or adoption. Each contributing commit must be anchored by a verifiable candidate. The verifier checks associated evidence, access holds and decision revisions again. Net-zero path changes are recorded as superseded. Related tickets sharing a PRD or parent, audience and approved text become one change entry. Retain the original tickets and evidence privately. Use change and audience on release.correct if the release contains multiple entries. This reconciliation operates at file granularity. Semantic reversions inside a file that also has surviving changes need explicit review.

### Verify the starting state

Use a reproducible starting condition for tests that depend on data or services. For example, two checkout journeys that both buy the last seat should each start with that seat available. Running the second journey on the first one's leftover database would test a different claim.

Set `environment` in the owner-approved project policy. Use `project.adopt` or `project.create` for a new project. For an existing one, read the project first and pass the **whole** policy and expected revision to `project.policy`. Preserve the other checks and limits. Millwright manages the reserved `millwright.environment` requirement for explicit fixtures and strict mode. A controller that lacks this check will report a missing executor.

| Mode | Behavior |
| --- | --- |
| `automatic` (default) | Check declared fixtures, registered PRD journeys and the built-in browser product. Ordinary projects without those inputs keep their existing checks and report that no additional starting state was requested. |
| `required` | Require a protected observation even for static-only work. With no fixture, verify a clean extraction of the source. Declare additional dependencies in `requires`. Remote checks lack starting-state evidence and block this mode. |
| `disabled` | Skip the additional check and disclose the limitation. Remove explicit environment requirements when opting out. Existing isolation, case checks and release controls still apply. |

For example, put this entry alongside the project's existing policy fields.

```json
{
  "environment": {
    "mode": "required",
    "adapter": "sqlite",
    "requires": ["sqlite", "seed"],
    "schema": "CREATE TABLE seats(id INTEGER PRIMARY KEY);",
    "seed": "INSERT INTO seats VALUES (1);",
    "counts": {"seats": 1}
  }
}
```

Use synthetic data only. The controller validates the archive, scratch contents, process count, network interfaces and user ID inside the same sandbox that runs the command. For SQLite it builds the fixture twice, compares file hashes and row counts, then hands the second copy to the check at `/tmp/fixture.sqlite`. Request `empty` instead of `seed` for a schema with no rows. Each local command or JSON case starts separately. The fault challenge restores the original fixture before testing whether the check catches a wrong result. Leftover scratch files, source changes or background processes can make a challenge inconclusive. Clean them up within the check. The built-in browser path inspects its running server before the journey. A local observation covers only that local environment. The remote verifier remains responsible for any remote checks.

Use `mission.status`, `check.plan` and `environment.plan` to see requirements without launching anything. A requirement such as a queue that no enabled adapter can supply blocks verification. The project stays editable. Inspect or propose the missing capability and repeat `check.run` with `fresh: true`. A check that needs a declared baseline runs against a fresh instance even if a previous component result could be reused. A repeat request for the same successful proof can reuse the complete proof. Its manifest references the starting-state evidence, and landing and release verify that evidence. An experimental environment or a passing setup alone cannot certify a product outcome.

The [execution provider](execution.md) controls where each check runs. Choosing a database fixture does not enable a provider, provision a machine, copy live data or grant access. A required provider that is unavailable still blocks dispatch.

### Plan and validate a disposable environment

Use `operation.plan` with a ticket ID and operation environment, check, test, verification, reproduction or delivery to see the selected controller, current policy and missing prerequisites without dispatching work. A planned operation still rechecks mutable authority before running. Inspect `environment.plan` directly with project or candidate. Both plans leave execution disabled.

```sh
millwright environment plan '{"project":"orchard","requires":["empty"]}'
millwright environment plan '{"project":"orchard","requires":["sqlite","queue","sink"]}'
```

Orchard bootstraps SQLite and inserts stock in one startup path. The first request reports unmet_requirements. Passing that requirement to prepare or reset fails before creating or destroying anything. For adopted repositories the default archive adapter extracts the verified source with clean temporary storage. To separate schema creation from seeding, provision this project policy.

```json
{"environment":{"adapter":"sqlite","schema":"CREATE TABLE schedule(id INTEGER PRIMARY KEY);","seed":"INSERT INTO schedule VALUES(1),(2);","counts":{"schedule":2}}}
```

Use `environment.prepare` with candidate and baseline empty to expose a schema with zero rows, then `environment.reset` with environment, generation and baseline ready for the seeded database at /tmp/fixture.sqlite. Each generation starts fresh. The adapter runs operator-approved fixture SQL only inside the isolated image. Custom images require a separately qualified probe and currently return unsupported.

The controller verifies container identity and scope, no external network, the immutable mount, extracted source, scratch contents, process count, SQLite integrity, expected record counts and Orchard stock. An independently supplied probe runs with isolated Python imports. Attestation receipts include database hashes, image and plan references, timing and generation. Use `environment.attest` with environment and generation to recheck. Unexpected runtime state quarantines that environment. `environment.native` runs owner-supplied argv in the disposable container under /tmp/app and marks it experimental. Never supply secrets. Native output cannot certify cleanliness. Reset validates the replacement before removing the old generation and leaves Git drafts alone. Use `environment.stop` after testing. A repeated stop returns no_op. These operations do not target serving releases.

Run `PYTHONPATH=tests python3 -m unittest -v test_delivery.Delivery.test_sqlite_adapter test_delivery.Delivery.test_environment_capabilities test_runtime.Runtime.test_preview` to exercise both SQLite strategies, a false clean report, state pollution, stale generations and preview revocation.

Dirty attestations trigger quarantine and disposal by immutable container ID. Inspect any `isolation_fault` before reusing the host. Run `PYTHONPATH=tests python3 -B -m unittest -v test_delivery_completion` for concurrent contamination, controlled payment retries, blocked egress, promotion readback, correction and cohort challenges. The synthetic payment ledger models local idempotency and event ordering. Python wall time can be fixed independently of monotonic latency and SQLite's own clock.
