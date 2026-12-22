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

The controller schedules a systemd user timer whose name starts with `millwright-updates-`. About every 15 minutes it looks up the newest release on GitHub. Only the installation that the controller's service runs is updated. A second one started with the same `MW_HOME` is left alone.

1. The manifest must carry a signature from a key this factory already trusts, and must not be older than the installed release.
2. A factory with application backups needs one from the last day. At least 2 GiB must be free.
3. The update waits while an attempt, a suite, a backup, a [recovery drill](factory-recovery.md) or another long request is running. After 12 hours behind, it pauses new work, lets running work finish and then continues. Newer releases and failed checks do not start the 12 hours again. After 14 hours an update no longer waits for a backup, a drill or a request, so one that hangs cannot hold it forever.
4. It pauses new work and runs the installed `recovery.py`, which checks every file and qualifies the new release beside the running one, including a Docker worker. A release that does not pass is never activated. It is tried again the next day. An installation that was cut off, for example by a reboot, is repeated once right away.
5. The supervisor switches the controller and watches it. If the new one fails, it returns to the last healthy release. That release is then skipped and the next one installs normally.
6. The updater ends its own pause, also after a crash or reboot. The controller's records show whether an update or a person made a pause, so a pause of yours stays. If someone changed the factory during the update, it stays paused and the `updates` row asks for a decision.
7. Each worker that was qualified before runs `commission` again, because a new release can change how work is checked. Autonomous work does not start on the new release until that passes. A failure is repeated once and then daily, and holds the `updates` row. One failing worker does not keep the others from being checked. The check also runs after a rollback, because one on the newer release does not count for the older one, and once after an upgrade by hand to 1.40 or newer. While updates are off, run `commission` yourself after a rollback or an upgrade. A worker whose machine or enrollment changed in the meantime is left for you to qualify.

Settings, projects and logins stay as they were. An open `claude` or `codex` conversation continues. The `factory` and `ask` sessions close and open again, and `ask` continues its saved conversation. The updater runs from its own copy beside `recovery.py`. A controller that has not answered the same question for half an hour counts as broken, so it can still receive the release that repairs it. Until then no answer counts as running work.

Copies of releases that nothing uses are removed after 14 days. The previous and last healthy releases stay.

A manual `platform rollback` holds the factory where it is. Turn updates off before you roll back, so a check in progress cannot get in between. Turning updates on again ends that hold. A later rollback holds again.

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
