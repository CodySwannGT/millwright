"""Automatic Millwright updates on a deployed factory. On by default. The operator can turn them off."""

from factory_common import encode, read, require, sha
from factory_control import host

EFFECTS = {
    True: "Install signed Millwright releases automatically. Full checks run about every 15 minutes. On supported "
          "hosts a lighter check about every minute can start a full check sooner. Configured reservations and "
          "unconfirmed jobs can delay installation. Each release is qualified beside the running release first. "
          "Running work finishes before the switch. A failed release is rolled back and skipped. Turning updates "
          "on also ends a hold left by a manual rollback.",
    False: "Stay on the installed release until updates are turned on again or someone upgrades this factory. It "
           "stops receiving fixes, including security fixes. An update already being installed finishes.",
}
HELD = {
    "release_failed_here": "The newest release failed on this factory and was rolled back. The next one installs "
                           "normally. Inspect the controller log before then.",
    "pinned_by_rollback": "Someone rolled this factory back by hand. To follow releases again, preview factory "
                          "updates {name} --on.",
    "release_refused": "The newest release did not pass its checks beside the running one. It is tried again daily. "
                       "Read journalctl --user -u 'millwright-updates*' on the host.",
    "release_withdrawn": "The newest published release is older than one this factory refused. The next one installs "
                         "normally.",
    "backup_overdue": "Fix the application backup. Updates wait for one from the last day.",
    "update_window": "Read factory updates {name}. Verify the priority job and its completion record. "
                     "A deferred check can resume on the next minute look.",
    "disk_low": "Free at least 2 GiB on the factory's data disk.",
    "untrusted_signer": "This factory does not trust the published signing key. If it uses a private feed, turn "
                        "updates off. Otherwise review the key before trusting it.",
    "controller_silent": "The controller did not answer. If that lasts for half an hour, the update installs anyway, "
                         "because it can be the repair. Check the controller service.",
    "worker_unqualified": "The worker has not passed its check on the new release, so autonomous work does not start. "
                          "It is repeated once, then daily. Run millwright commission --fresh on the host to see why.",
    "check_failed": "Check outbound HTTPS from the host to github.com, then journalctl --user -u "
                    "'millwright-updates*'.",
    "update_overdue": "An update has waited for two days. Check for an attempt that never ends.",
    "paused_during_update": "Someone changed the factory while an update had paused new work. Check its status, then "
                            "run millwright resume on the host when work can start.",
    "still_paused": "The controller did not answer when an update tried to end its pause. It tries again within half "
                    "an hour. Check the controller service.",
    "programs_edited": "The supervisor, its backup or the installer differs from the expected copy. It was kept. "
                       "Check those files against the signed releases before resolving a pending restart.",
    "supervisor_changed": "The installation changed during a supervisor restart. Preserve both copies and "
                          "updates-seen.json. Follow Interrupted restarts in the factory updates guide.",
    "release_drift": "The running release no longer matches its signed file list, so no supervisor or "
                     "installer was copied from it. Updates still install.",
    "supervisor_refused": "The new supervisor could not be confirmed. The previous copy runs again and the "
                          "unconfirmed one is skipped. Read journalctl --user -u 'org.millwright.*' "
                          "on the host.",
    "supervisor_failed": "Neither the new nor the previous supervisor copy started the release again. Check the "
                         "controller service on the host now.",
    "settings_unreadable": "The saved choice is damaged, so updates are stopped. Preview factory updates {name} with "
                           "--on or --off again.",
}
STATES = {
    "stopped": "Check the millwright-updates timer on the host. Restarting the controller schedules it again.",
    "stale": "No check has finished for a day. Read journalctl --user -u 'millwright-updates*' on the host.",
}


def readiness(name, row):
    """Return ok, reason, next step, owner, state and details. Off by choice never holds readiness back."""
    if row["state"] == "missing":
        return (False, "unsupported_release", "Upgrade this factory once. Later releases then install themselves.",
                "agent", "partial", {})
    extra = {k: row[k] for k in ("installed", "latest", "checked", "updated", "deferred") if k in row}
    state = row["state"]
    if state in ("off", "unsupported"):
        return False, dict(off="turned_off", unsupported="unsupported_host")[state], "", "none", "off", extra
    if state in STATES:
        return False, "updates_" + state, STATES[state], "agent", "partial", extra
    if state == "held":
        step = HELD.get(row["reason"], "Read journalctl --user -u 'millwright-updates*' on the host.")
        owner = "human" if row["reason"] == "paused_during_update" else "agent"
        return False, row["reason"], step.format(name=name), owner, "partial", extra
    return True, "observed", "", "none", "ready", dict(extra, detail=state)


def starvation(row):
    """Whether the host had the CPU to judge releases, from the supervisor's last report through the updater."""
    seen = row.get("starved") if isinstance(row, dict) else None
    if not seen:
        return True, "observed", "", "none", "ready", {}
    return (False, "host_starved",
            f"The supervisor found this host short of CPU for {seen['checks']} health checks and waited before "
            "judging the release. Check CPU credits, steal and load on the host. Reduce the load, or get "
            "authorization for more CPU (unlimited credits or a larger instance), which costs money.",
            "agent", "partial", dict(starved_since=seen["since"], starved_checks=seen["checks"]))


def ask(c, receipt, action):
    """Talk to the updater itself. It stays in place when the active release is older or its controller is down."""
    capability = ""
    if action == "windows" or action.startswith("set-windows "):
        capability = ("if ! grep -qxF '# millwright-update-windows-v1' \"$f\"; then "
                      "echo '{{\"state\": \"missing\"}}'; exit; fi; ")
    return host(c, receipt, "for f in {prefix}/update.py {prefix}/current/scripts/update_host.py; do "
                "if [ -f \"$f\" ]; then " + capability + "exec python3 -IB \"$f\" " + action + "; fi; done; "
                "if [ \"$(uname -sm)\" = 'Linux x86_64' ]; then echo '{{\"state\": \"missing\"}}'; "
                "else echo '{{\"state\": \"unsupported\"}}'; fi")


def update_windows(path, c, receipt, a):
    """Bind approval to the factory and the exact schedule it replaces. Never change on/off or a pin."""
    from update_host import validate_windows, window_revision
    try:
        jobs = validate_windows(read(a.windows))
    except (TypeError, ValueError):
        require(False, "invalid_update_windows")
    current = ask(c, receipt, "windows")
    require(current.get("state") != "unsupported", "unsupported_host")
    require("revision" in current and "jobs" in current, "upgrade_factory_first")

    def proposal(previous):
        return dict(name=path.name, controller=receipt["controller"], instance=receipt["instance"],
                    config=receipt["config"], previous=previous, windows=jobs,
                    effect="Defer automatic updates through each reservation and until its exact job is confirmed. "
                           "Missing or failed jobs can block fixes indefinitely. Job adapters are installed separately."
                           if jobs else "Remove all priority job reservations from automatic updates.")

    plan = proposal(current["revision"])
    digest = sha(encode(plan))
    if a.approve is None:
        return dict(proposal=plan, plan_sha256=digest, replacing=current["jobs"])
    previous = current["revision"]
    if a.approve != digest:
        # A lost reply may have left the rename visible before its directory was synced.
        require(current["jobs"] == jobs and "previous" in current
                and a.approve == sha(encode(proposal(current["previous"])))
                and current["revision"] == window_revision(current["previous"], jobs), "approval_mismatch")
        previous = current["previous"]
    request = dict(previous=previous, jobs=jobs)
    expected = dict(request, revision=window_revision(request["previous"], jobs))
    result = ask(c, receipt, "set-windows " + encode(request).hex())
    require(result == expected and ask(c, receipt, "windows") == expected, "windows_unconfirmed")
    return dict(name=path.name, windows=result)


def updates(path, c, a):
    receipt = read(path / "deployment.json")
    require(receipt["config"] == sha(encode(c)) and receipt["name"] == path.name and receipt.get("controller"),
            "run_factory_status")
    if getattr(a, "windows", None) is not None:
        require(not (a.on or a.off), "conflicting_update_options")
        return update_windows(path, c, receipt, a)
    require(a.approve is None or a.on or a.off, "choose_on_or_off")
    if not (a.on or a.off):
        return dict(name=path.name, updates=ask(c, receipt, "status"))
    plan = dict(name=path.name, controller=receipt["controller"], instance=receipt["instance"], updates=a.on,
                effect=EFFECTS[a.on])
    digest = sha(encode(plan))
    if a.approve is None:
        return dict(proposal=plan, plan_sha256=digest)
    require(a.approve == digest, "approval_mismatch")
    state = ask(c, receipt, "status")["state"]
    require(state != "missing", "upgrade_factory_first")
    require(state != "unsupported", "unsupported_host")
    result = ask(c, receipt, "on" if a.on else "off")
    require(result["enabled"] is a.on, "updates_unconfirmed")
    return dict(name=path.name, updates=result, next=f"Run millwright factory status {path.name}.")
