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

## What happens on the factory

The controller schedules a systemd user timer whose name starts with `millwright-updates-`. About every 15 minutes it looks up the newest release on GitHub. A second, lighter timer (`millwright-watch-…`, named apart so that nothing reads it as an update in progress) asks GitHub once a minute only where its latest release points, downloading nothing. When that names a release this factory has not checked, it starts the full check at once, unless a check is already running, in which case it tries again the next minute. A start that joined a check already under way may end before that check saw the release, so if no check has finished since, the look starts one more. A new release is therefore usually found within about a minute of becoming latest; installing it takes as long as the full check and any wait below. A release the factory holds back is not checked again every minute; the 15-minute check retries it. Since a rollback can put back an updater without the light look, its timer then skips each run until a newer updater returns. Turning updates off stops both timers. Only the installation that the controller's service runs is updated. A second one started with the same `MW_HOME` is left alone.

1. The manifest must carry a signature from a key this factory already trusts, and must not be older than the installed release.
2. A factory with application backups needs one from the last day. At least 2 GiB must be free.
3. The update waits while an attempt, a suite, a backup, a [recovery drill](factory-recovery.md) or another long request is running. After 12 hours behind, it pauses new work, lets running work finish and then continues. Newer releases and failed checks do not start the 12 hours again. If a check sees only the installed or an older release, new work can start again. A single such check may reflect a stale reply. If the same eligible package returns within 30 minutes on the same installation with the same update choice, the wait resumes without counting the gap. A second such check ends the wait. After 14 hours an update no longer waits for a backup, a drill or a request, so one that hangs cannot hold it forever.
4. It pauses new work and runs the installed `recovery.py`, which checks every file and qualifies the new release beside the running one, including a Docker worker. A release that does not pass is never activated. It is tried again the next day. An installation that was cut off, for example by a reboot, is repeated once right away.
5. The supervisor switches the controller and watches it. If the new one fails, the supervisor attempts to restore the previous healthy release. This requires an intact, [still trusted rollback target](ops.md#keep-a-rollback-target-during-planned-key-rotation). After a successful fallback, the updater skips the failed release and can install the next one. Three failed health checks in a row count as a failure, and a controller that ends counts at once. A host that is short of CPU fails health checks whichever release runs, so while at least a quarter of its CPU time is taken by the hypervisor or a burst-credit limit, or tasks wait for a CPU at least half the time while other work than the controller's service used most of the busy CPU, a failed check is logged as `host starved, check not counted` and waits. At most 30 such checks, about ten minutes, wait, so a broken release on a starved host still returns. A release that keeps the CPU busy itself is not excused by waiting tasks, only by time taken from the host, and that wait is limited the same way. `factory status` then shows a `cpu` row with `host_starved` for an hour. Check CPU credits, steal and load. More CPU, through unlimited credits or a larger instance, costs money and needs authorization.
6. The updater ends its own pause, also after a crash or reboot. The controller's records show whether an update or a person made a pause, so a pause of yours stays. If someone changed the factory during the update, it stays paused and the `updates` row asks for a decision.
7. Each worker that was qualified before runs `commission` again, because a new release can change how work is checked. Autonomous work does not start on the new release until that passes. A failure is repeated once and then daily, and holds the `updates` row. One failing worker does not keep the others from being checked. The check also runs after a rollback, because one on the newer release does not count for the older one, and once after an upgrade by hand to 1.40 or newer. While updates are off, run `commission` yourself after a rollback or an upgrade. A worker whose machine or enrollment changed in the meantime is left for you to qualify.

Settings, projects and logins stay as they were. An open `claude` or `codex` conversation continues. The `factory` and `ask` sessions close and open again, and `ask` continues its saved conversation. The updater runs from its own copy beside `recovery.py`. The installer `recovery.py` and the supervisor `supervise.py` beside the releases are also replaced with the copies of the release that runs healthy on the factory, never of one that a rollback left in place. They are copied only while that release still matches its signed file list (`release_drift` otherwise), and only over a copy that came from some release. A copy edited by hand or replaced with a link is kept and the row says `programs_edited`; updates still install. The previous copies stay as `recovery.py.previous` and `supervise.py.previous`. A rollback that the installer refuses, for example on a release that already replaced a failed one, starts the same release again instead of ending the supervisor. A controller that has not answered the same question for half an hour counts as broken, so it can still receive the release that repairs it. Until then no answer counts as running work.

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
