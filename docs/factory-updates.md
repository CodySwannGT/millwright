# Automatic Millwright updates

A Linux factory installs each new published Millwright release by itself. This is on by default for new factories, and it turns on for an existing factory when it is first upgraded to 1.40 or newer. The operator can turn it off.

## Read, turn off or turn on

```sh
millwright factory updates forge
millwright factory updates forge --off
millwright factory updates forge --off --approve UPDATES_DIGEST
millwright factory updates forge --on
millwright factory updates forge --on --approve UPDATES_DIGEST
```

The first command only reads the state. A factory with updates turned off stays on its release and stops receiving fixes, including security fixes. A controller restart does not turn them on again. You can still upgrade that factory by hand.

These commands talk to the updater itself, so they also work after a rollback to a release before 1.40 or when the controller is down. An update that is already being installed finishes. One that is still downloading or waiting stops.

## Hold new releases on one factory

Use an eligibility hold when just this factory needs time to recover. Work continues under the existing decisions. The hold changes neither the update timer nor a manual pause, a rollback pin, a priority reservation or any worker grant. It also delays fixes, including security fixes. A possible release defect still needs a stop across the release lane.

```sh
millwright factory updates forge --hold --reason "Waiting for a verified backup"
millwright factory updates forge --hold --reason "Waiting for a verified backup" --approve HOLD_DIGEST
millwright factory updates forge
millwright factory updates forge --release-hold
millwright factory updates forge --release-hold --approve RELEASE_DIGEST
```

Review the proposal before applying its digest. Include the same options on both calls. Approval is specific to the deployment, previous decision, workstation operator and exact request. Use a short reason safe for the operator log, with no secrets or customer data. The operator field records the account and numeric user ID on the workstation. People sharing an account have the same identity here.

Choose one end condition when creating the hold. With no option it stays until an approved `--release-hold`. A deadline such as `--until 2027-01-15T18:00:00Z` uses the factory's UTC clock. With `--until-healthy`, a fresh `health --controller` must find no alerts and an unpaused factory, with the same controller instance and revision before and after. Both automatic conditions wait for a full update check on a settled installation. A status read cannot end a hold. A stopped timer, updates turned off or a priority job can delay that check. An explicit release is always a separate decision and never turns updates on.

Read `updates.eligibility`. The nested state and the result of the last update check answer different questions.

| State | What to do |
| --- | --- |
| `pending` | Keep treating the factory as exposed to a release. Check `waiting`. A download can stop before pausing, but an already admitted installation may finish. Read again after settlement. |
| `held` | Check the exact serving digest in `active`, the request in `action` and the decision revision. Only this state confirms the hold. The newest signed offer declined under the same decision appears in `declined` when observed. |
| `released` | Check `ended` on a completed decision. Ordinary update rules, pauses and pins still apply. No eligibility row on an older host proves nothing about coverage. |

Confirmation requires both the updater and installer to be idle, the installed, healthy, current and serving versions to agree, and no outstanding update work. The responding controller must match the deployment. The updater on disk must match the active release and any available automatic rollback release must also support the hold. This control applies to the managed Linux updater. Use just one update path on each installation.

**First upgrade.** If `waiting` says `rollback_updater`, the current updater can decline every new release while an automatic rollback could still restore a program that ignores the hold. Waiting alone cannot resolve this. Keep distribution stopped if this factory must be protected. After recovery, review ending the pending hold, complete the next compatible upgrade under normal safeguards and check both copies before relying on a new hold. Keep the rollback copy. Older operator tools may report ready or omit the decision entirely. Use a current operator and verify the nested state directly.

After a lost reply, read first. A `confirmation` wait can follow an interrupted save. Repeating the exact approved command completes the same decision. A newer decision invalidates that approval. Preserve an unreadable record and its receipt for inspection. Never delete it or use `--on` as a substitute for releasing a hold. Recheck before relying on the result during publication, including whether the end condition can occur during delivery.

### Operator RPC

```sh
printf '%s' '{"schema":1,"op":"updates.eligibility","args":{}}' | millwright factory updates forge --rpc
printf '%s' '{"schema":1,"op":"updates.hold","args":{"reason":"Verify the next normal cycle","until_healthy":true}}' | millwright factory updates forge --rpc
printf '%s' '{"schema":1,"op":"updates.release","args":{}}' | millwright factory updates forge --rpc
```

The workstation supplies the name and any `--approve DIGEST` on the command line. The input accepts one request up to 8 KiB. Only `updates.hold` takes parameters. It requires a printable `reason` of 1–240 characters without leading or trailing whitespace, with optional `until` or `until_healthy`. The ordinary worker RPC has no such authority. For the separately enabled MCP tools see [the operator guide](operator-agent.md#scoped-update-holds). Run `PYTHONPATH=tests python3 -B -m unittest -v test_update_holds` with a built launcher for the offline checks.

## Reserve time for recovery jobs

A managed Linux factory can give priority to a scheduled archive or recovery rehearsal. By default there are no reservations. This setting affects automatic Millwright updates only. It never launches a job, changes a pin or turns updates on. Continue coordinating manual upgrades, operator maintenance and emergency recovery separately.

An operator supplies the complete list in a JSON file. For example, `jobs.json` could contain

```json
[
  {"name":"archive", "days":[1,2,3,4,5,6,7], "times":["00:00","12:00"], "lead_seconds":900},
  {"name":"rehearsal", "days":[7], "times":["04:00"], "lead_seconds":900}
]
```

Days run from Monday (1) through Sunday (7). Use sorted, distinct days and UTC times. Give each job a distinct name of up to 48 lowercase letters, digits and hyphens, starting with a letter. The list accepts at most 16 jobs and 4 KiB of normalized JSON. `lead_seconds` is a whole number from 0 through 86399. The example reserves the preceding 15 minutes. Measure the time needed to finish or recover an operation on this host before choosing a lead. A long operation already underway can still delay a job. Overlapping reservations can prevent every update.

```sh
millwright factory updates forge --windows jobs.json
millwright factory updates forge --windows jobs.json --approve PLAN_SHA256
millwright factory updates forge
```

Review both the factory identity and the schedule being replaced. Approval is tied to the deployment and the previous revision. After a lost reply, read the settings or repeat the same approved request. If another change won the race, review a fresh preview. To remove reservations, preview and approve an empty list (`[]`). This preserves job records and the existing on/off choice.

### Connect both sides

The operator must integrate each priority job separately. Keep reviewed copies of [priority_job.py](../scripts/priority_job.py) and [update_host.py](../scripts/update_host.py) together outside the rotating release. Use the account that owns the installation with its normal service environment, including `MW_HOME`, the systemd user bus and a trusted program path. Use a local filesystem with shared directory locks and durable rename. Run the job and its independent result check inside the context. The following illustrates the interface with site-provided functions.

```python
from priority_job import priority_job

with priority_job(prefix, "archive", scheduled_epoch_seconds) as confirm:
    version = create_archive()
    confirm(verify_offsite_version_and_hash_receipt(version))
```

Pass the fixed absolute installation prefix and the original scheduled UTC minute in epoch seconds, even for a late start. Confirm once with the lowercase SHA-256 hex digest of the verified receipt. Keep that receipt. The adapter records the digest and cannot judge the storage provider's result. Do not send a background job and leave the context before it finishes. A new schedule waits for the most recent due slot to be confirmed. Plan the first run accordingly. Verify both the active updater and the fallback release support reservations before relying on them. An older updater after rollback may ignore them.

The job has exclusive use of `priority/NAME` through confirmation. The active, healthy and serving versions and the `current` link must agree before work starts and again before success. An unsettled controller prevents entry. Recover and verify the service before trying a job that never entered. If another service owns the upload or verification, coordinate the entire operation before enabling the reservation. Protecting just the local archive step leaves the rest exposed.

A pending start survives process loss, failed verification and unhandled exceptions. Later slots can run. Automatic updates still wait for every pending start to be resolved and for `last.json` to match the most recent slot. Verify an uncertain result independently. For a confirmed result with a lost acknowledgement, import `reconcile` from `priority_job` and call `reconcile(prefix, name, due, started, receipt_digest)` with the exact saved start. An interrupted confirmation keeps its own verified digest across later completions. A mismatch stops reconciliation. Never retry an uncertain external effect to obtain a receipt. Inspect a failed job under the site's recovery procedure. Do not delete its evidence.

### What an update waits for

The full check takes shared locks without waiting, releases them for the download, then checks again before pausing work. The installer inherits the locks and rechecks the reservation after qualification and immediately before switching. Crossing the deadline can leave a verified archive staged while the previous version serves. An uncertain switch keeps the usual failure protections. The updater checks again before starting another worker check. The supervisor can still recover a failed release.

`factory updates` shows the policy revision, installed, healthy and observed serving digests, prior release, pin and failure under `windows` and `activation`. A missing serving digest means that observation is unavailable. `deferred` reports the job, due time and reason when known. The next minute look can start a fresh full check for the same tag after the reservation clears. The reported earliest look is a lower bound. A stopped timer or a missing completion has no guaranteed retry time. The ordinary full timer remains in place, and each check repeats the existing signature, backup, disk, work and rollback checks.

Status checks the local locks and receipts afresh even when the release feed is unreachable. In `deferred`, `observed` dates that read and `at` dates the latest matching attempt, or is null when none was recorded. A known reservation or occupied lock reports `waiting`. A missing, pending or inconsistent record holds the update. Prior failures and stopped or stale timers remain visible.

An unresolved job takes precedence over an ordinary wait, regardless of schedule order. For a pending start, `due` identifies the oldest unresolved slot of the reported job. A running job can have its own start record. A different pending slot still requires attention, even while the job holds its lock.

An automatic switch with reservations requires the `# millwright-update-windows-v1` compatibility marker in both signed programs, `scripts/update_host.py` and `scripts/release.py`. Preserve that marker only while the programs support this protocol.

Run `PYTHONPATH=tests python3 -B -m unittest -v test_update_windows` to exercise late starts, interrupted receipts, inherited locks, signed installation boundaries and resumed worker checks.

## What happens on the factory

The controller schedules a systemd user timer whose name starts with `millwright-updates-`. About every 15 minutes it looks up the newest release on GitHub. A second, lighter timer (`millwright-watch-…`, named apart so that nothing reads it as an update in progress) asks GitHub once a minute only where its latest release points, downloading nothing. When that names a release this factory has not checked, it starts the full check at once, unless a check is already running, in which case it tries again the next minute. A start that joined a check already under way may end before that check saw the release, so if no check has finished since, the look starts one more. A new release is therefore usually found within about a minute of becoming latest; installing it takes as long as the full check and any wait below. A release the factory holds back is not checked again every minute; the 15-minute check retries it. Since a rollback can put back an updater without the light look, its timer then skips each run until a newer updater returns. Turning updates off stops both timers. Only the installation that the controller's service runs is updated. A second one started with the same `MW_HOME` is left alone.

1. The manifest must carry a signature from a key this factory already trusts, and must not be older than the installed release.
2. A factory with application backups needs one from the last day. At least 2 GiB must be free.
3. The update waits while an attempt, a suite, a backup, a [recovery drill](factory-recovery.md) or another long request is running. After 12 hours behind, it pauses new work, lets running work finish and then continues. Newer releases and failed checks do not start the 12 hours again. If a check sees only the installed or an older release, new work can start again. A single such check may reflect a stale reply. If the same eligible package returns within 30 minutes on the same installation with the same update choice, the wait resumes without counting the gap. A second such check ends the wait. After 14 hours an update no longer waits for a backup, a drill or a request, so one that hangs cannot hold it forever.
4. It pauses new work and runs the installed `recovery.py`, which checks every file and qualifies the new release beside the running one, including a Docker worker. A release that does not pass is never activated. It is tried again the next day. A check that could not finish, because Docker did not answer or the machine was too slow, is repeated from its start, up to three times. If it is still cut off, the next 15-minute check tries once more before the daily rhythm begins. A wrong answer is never repeated, and neither is a check that was cut off when it is not certain what it had answered by then. Both wait for the next day. `why` in `factory updates NAME` has the [cause](ops.md#signed-upgrades), what was expected and what came. An installation that was cut off, for example by a reboot, is repeated once right away.
5. The supervisor switches the controller and watches it. If the new one fails, the supervisor attempts to restore the previous healthy release. This requires an intact, [still trusted rollback target](ops.md#keep-a-rollback-target-during-planned-key-rotation). After a successful fallback, the updater skips the failed release and can install the next one. Three failed health checks in a row count as a failure, and a controller that ends counts at once. A host that is short of CPU fails health checks whichever release runs, so while at least a quarter of its CPU time is taken by the hypervisor or a burst-credit limit, or tasks wait for a CPU at least half the time while other work than the controller's service used most of the busy CPU, a failed check is logged as `host starved, check not counted` and waits. At most 30 such checks, about ten minutes, wait, so a broken release on a starved host still returns. A release that keeps the CPU busy itself is not excused by waiting tasks, only by time taken from the host, and that wait is limited the same way. `factory status` then shows a `cpu` row with `host_starved` for an hour. Check CPU credits, steal and load. More CPU, through unlimited credits or a larger instance, costs money and needs authorization.
6. The updater ends its own pause, also after a crash or reboot. The controller's records show whether an update or a person made a pause, so a pause of yours stays. If someone changed the factory during the update, it stays paused and the `updates` row asks for a decision.
7. The updater calls `commission` again for previously qualified workers. If a worker is still qualified and its fingerprint matches, the command returns the existing result. Otherwise it runs a fresh probe and records the result. Autonomous work requires a qualified worker. A failure is repeated once and then daily, and holds the `updates` row. One failing worker does not keep the others from being checked. The updater checks again after a rollback and once after a manual upgrade to 1.40 or newer. While updates are off, run `commission` yourself after a rollback or an upgrade. A worker whose machine or enrollment changed in the meantime is left for you to qualify.

Settings, projects and logins stay as they were. An open `claude` or `codex` conversation continues. The `factory` and `ask` sessions close and open again, and `ask` continues its saved conversation. The updater runs from its own copy beside `recovery.py`.

**Verify the running release and the helper files separately.** The previous healthy release supplies the installer for a switch. After `updated`, the new controller can already be serving while `recovery.py` still matches the previous release. A later full check with no newer release to install refreshes the helpers. The one-minute look alone does not refresh them.

For a complete file check, compare `recovery.py` and `supervise.py` beside the releases with `scripts/release.py` and `scripts/supervise.py` in the healthy release. If a helper matches only the previous release, retain the observation and compare again after the next full check. Record the switch time and the later verification time separately.

The updater skips a release pinned after rollback. It copies helpers only while the healthy release matches its signed file list (`release_drift` otherwise), and only replaces copies it recognizes. A copy edited by hand or replaced with a link is kept and the row says `programs_edited`. Updates can still install. The previous copies stay as `recovery.py.previous` and `supervise.py.previous`. A rollback that the installer refuses, for example on a release that already replaced a failed one, starts the same release again instead of ending the supervisor. A controller that has not answered the same question for half an hour counts as broken, so it can still receive the release that repairs it. Until then no answer counts as running work.

Copies of releases that nothing uses are removed after 14 days, and sooner once three newer unused copies exist, which limits how much disk frequent releases use. The active, previous, last healthy and any release being installed or served always stay. Cleanup waits for a later check if the running release is unknown or changes during cleanup.

A manual `platform rollback` holds the factory where it is. Turn updates off before you roll back, so a check in progress cannot get in between. Turning updates on again ends that hold. A later rollback holds again.

## Interrupted restarts

A newer supervisor reloads itself when it switches releases. The updater can restart an older one after verifying that work has paused and drained. It saves the active release and hashes of both supervisor files in `updates-seen.json`. A lost reply triggers another check. The same process and start time must serve the active release at two observations with the expected supervisor loaded. Older supervisors cannot report their code digest. Linux rounds the boot time and process start time, so the updater allows one second and one clock tick after placing the file before it checks for a safe restart. The observed process still has to start strictly after the last file change, including the rename into place.

The updater distinguishes placing the file, requesting a restart and restoring the previous version. A cancellation before dispatch keeps the candidate eligible. A process loss at the dispatch boundary can leave the restart uncertain. If confirmation fails after the restart decision, the updater records the refusal before restoring the previous file. A failure of the old service before dispatch leaves the new program eligible. It checks the pause and activity again before restarting a live service. When systemd explicitly reports a failed unit, no main PID remains and no controller request or recovery drill is visible, the updater can [start the previous supervisor without stopping a newly running service](https://man7.org/linux/man-pages/man1/systemctl.1.html). A missing answer alone cannot authorize that start. Local recovery can run when the release feed is down. The feed check still reports the outage.

The `supervisor_refused` result means the previous copy recovered. The refused copy stays excluded. If both copies fail, `supervisor_failed` holds another restart for a day. Check the controller service. An eligible newer release can still repair the factory after the ordinary drain.

If a manual rollback changes the installation during a restart, `supervisor_changed` prevents replay. Turn updates off and let any active check finish. Preserve `updates-seen.json`, `install.json`, `supervise.py` and `supervise.py.previous`. Compare the previous file with the corresponding signed release and the recorded previous digest when present. Stop if the files disagree, the previous digest was refused, or there is no independent evidence of the previous program. In an idle maintenance window, restore the verified prior bytes to `supervise.py` by atomic replacement, retaining the backup. Leave the journal intact. When ready to accept an eligible repair, turn updates on again. Verify the running release, supervisor, worker qualification and the end of the updater's own pause.

## Readiness

`millwright factory status forge` has one `updates` row.

| State | Meaning |
| --- | --- |
| `ready` | On and checking. `detail` says whether the factory is current, just updated, waiting for work, draining before an update or switching |
| `off` | Turned off, or a host this does not support. It never affects readiness |
| `restricted` | An eligibility hold was confirmed. Local work keeps its own readiness checks |
| `partial` | Something holds the update back, no check has finished for a day, or an update has waited for two days. The row names the reason and the next step |

A factory on a release before 1.40 reports `unsupported_release`. It needs one last upgrade by hand.

## Limits

Updates come from the public release feed for Linux on x86-64. macOS factories and factories that trust only a private signing key do not follow it. An update never changes the operating system, Rex, Tailscale or the pinned worker agents. A release that needs a newer Chromium cannot qualify until an administrator installs it, as described in [host setup](aws-host.md#authority-and-dependencies). Update the operator's own Millwright as well, because an older copy may not know a newer factory's options.

A published release reaches every factory that follows updates without another approval. Treat publication as a deployment to all of them.

## Offline compatibility checks for operator tools

An independently maintained monitor can approve the exact runtime it reviewed across subsequent patch numbers. Keep its reviewed copy of `scripts/installed_release.py`, policy and signing key fingerprint outside the installed release. Load no code from the candidate during this check. For each operation supply its own allowed runtime digests. Obtain these SHA-256 values by independent review of the complete `engine/` and `scripts/` inventory, including executable bits. Never learn an approval from the running installation.

The installer keeps the exact public manifest bytes and signature in `install.json` under `attestations[archive_digest]` when activation and its final probe succeed. A staged or failed activation cannot add a new approval. A pinned rollback can use its previously retained attestation with the feed disconnected. The expiry guards admission to the installer. The monitor is checking an already active installation and cannot authorize an update or override a pin.

Use `reviewed_runtime(state, files, signer=..., host=..., channel=..., family="millwright 1.40", approved=...)` on a stable snapshot. The caller must check that `current` resolves to the active version under its trusted prefix, reject links inside that tree, measure every regular file as a relative path mapped to [SHA-256, executable boolean], and recheck the file identities, link and installation record after measurement. Use a trusted OpenSSL on the operator path. The function returns the reviewed code digest only when the signed installation and complete measured inventory match. A patch with identical code can change signed documents. Changed runtime code, a new release family, revoked trust, missing evidence or a pending switch requires separate handling. For legacy installations preserve existing exact approvals until updated, with no fallback from an invalid attestation.

Run `PYTHONPATH=tests python3 -B -m unittest -v test_factory_updates.InstalledRelease` for real signed local feeds, staged delivery, failed health checks, file drift and offline rollback.
