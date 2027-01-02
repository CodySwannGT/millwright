"""Automatic Millwright updates on a deployed factory. On by default. The operator can turn them off."""

from datetime import datetime, timezone
import json
import os
import pwd
import re
import sys

from factory_common import encode, read, require, sha, unique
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
    "unreadable_hold": "Keep updates blocked. Check eligibility.json and its prior receipt on this factory.",
    "release_failed_here": "The newest release failed on this factory and was rolled back. The next one installs "
                           "normally. Inspect the controller log before then.",
    "pinned_by_rollback": "Someone rolled this factory back by hand. To follow releases again, preview factory "
                          "updates {name} --on.",
    "release_refused": "The newest release did not pass its checks beside the running one. It is tried again daily, "
                       "and once sooner if a check was only cut off. Read why in factory updates {name}, or "
                       "journalctl --user -u 'millwright-updates*' on the host.",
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


def hold_advice(row):
    if row.get("state") == "pending" and row.get("waiting") == "rollback_updater":
        return {"next": "Keep distribution stopped for this factory. An automatic rollback could ignore the hold. "
                "Waiting cannot upgrade that copy. After recovery, review ending this hold and completing "
                "a second compatible upgrade. Keep the rollback copy."}
    return {}


def readiness(name, row):
    """Return ok, reason, next step, owner, state and details. Off by choice never holds readiness back."""
    if row["state"] == "missing":
        return (False, "unsupported_release", "Upgrade this factory once. Later releases then install themselves.",
                "agent", "partial", {})
    extra = {k: row[k] for k in ("installed", "latest", "checked", "updated", "deferred", "why") if k in row}
    eligibility = row.get("eligibility", {})
    if eligibility:
        extra["eligibility"] = {k: eligibility[k] for k in ("state", "waiting", "declined") if k in eligibility}
    state = row["state"]
    if eligibility.get("state") == "pending" and state not in (*STATES, "held"):
        step = hold_advice(eligibility).get("next", f"Read factory updates {name} again before relying on the hold.")
        return False, "hold_pending", step, "agent", "partial", extra
    if state in ("off", "unsupported"):
        return False, dict(off="turned_off", unsupported="unsupported_host")[state], "", "none", "off", extra
    if state in STATES:
        return False, "updates_" + state, STATES[state], "agent", "partial", extra
    if state == "held":
        step = HELD.get(row["reason"], "Read journalctl --user -u 'millwright-updates*' on the host.")
        owner = "human" if row["reason"] == "paused_during_update" else "agent"
        return False, row["reason"], step.format(name=name), owner, "partial", extra
    if eligibility.get("state") == "held":
        return False, "eligibility_hold", "", "none", "restricted", extra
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
    if action == "eligibility" or action.startswith("set-eligibility "):
        capability = ("if ! grep -qxF '# millwright-update-hold-v1' \"$f\"; then "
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


def hold_request(a):
    """Only the workstation can supply an approval. Never accept one, a factory or an actor via RPC."""
    hold, release = getattr(a, "hold", False), getattr(a, "release_hold", False)
    reason, until = getattr(a, "reason", None), getattr(a, "until", None)
    healthy = getattr(a, "until_healthy", False)
    rpc = getattr(a, "rpc", False)
    require(hold or reason is None and until is None and not healthy, "hold_required")
    if not (hold or release or rpc):
        return None
    require(not (a.on or a.off or getattr(a, "windows", None) is not None)
            and (hold, release, rpc).count(True) == 1, "conflicting_update_options")
    if not rpc:
        return ("hold", dict(reason=reason, until=until, until_healthy=healthy)) if hold else ("release", {})
    raw = sys.stdin.buffer.read(8193)
    require(len(raw) <= 8192, "invalid_hold_request")
    q = json.loads(raw, object_pairs_hook=unique)
    require(type(q) is dict and set(q) == {"schema", "op", "args"} and type(q["schema"]) is int
            and q["schema"] == 1 and type(q["args"]) is dict and q["op"] in
            ("updates.eligibility", "updates.hold", "updates.release"), "invalid_hold_request")
    op, args = q["op"].split(".")[1], q["args"]
    require(set(args) <= {"reason", "until", "until_healthy"} if op == "hold" else not args, "invalid_hold_request")
    require("until" not in args or isinstance(args["until"], str), "invalid_hold_deadline")
    return op, args


def hold_action(controller, op, args):
    user = os.geteuid()
    reason = args.get("reason")
    require(op == "release" or isinstance(reason, str), "reason_required")
    until = args.get("until")
    if until is not None:
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        try:
            date = datetime.strptime(until, fmt).replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            require(False, "invalid_hold_deadline")
        require(date.strftime(fmt) == until, "invalid_hold_deadline")
        until = int(date.timestamp())
    return dict(controller=controller, operator=f"{pwd.getpwuid(user).pw_name}:{user}", reason=reason,
                until=until, healthy=args.get("until_healthy", False))


def check_decision(row, controller=None):
    """Check a typed reply, including an independent read after a change. Never infer success from transport."""
    from update_host import holding, validate_decision
    error = "hold_unconfirmed"
    require(isinstance(row, dict) and "revision" in row, error)
    if row["revision"] is None:
        require(row == dict(revision=None, state="released"), error)
        return
    try:
        validate_decision(row)
        if controller is not None:
            require(row["action"]["controller"] == controller, "changed_controller")
        expected = {"state", "previous", "revision", "action", "at", "ended"}
        if row["state"] == "held":
            require(holding(row) and re.fullmatch("[a-f0-9]{64}", row["active"]), error)
            expected.add("active")
            if "declined" in row:
                offer = row["declined"]
                require(set(offer) == {"revision", "release", "sequence", "version", "at"}
                        and offer["revision"] == row["revision"]
                        and re.fullmatch("[a-f0-9]{64}", offer["release"])
                        and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", offer["version"])
                        and type(offer["sequence"]) is int and offer["sequence"] > 0
                        and type(offer["at"]) is int and offer["at"] > 0, error)
                expected.add("declined")
        elif row["state"] == "pending":
            require(row["waiting"] == "confirmation" or holding(row) and row["waiting"] in (
                    "serving", "settlement", "updater_copy", "current_updater", "rollback_updater",
                    "updater", "installer", "controller", "unknown"), error)
            expected.add("waiting")
        else:
            require(row["state"] == "released" and not holding(row), error)
        require(set(row) == expected, error)
    except (KeyError, ValueError, TypeError):
        require(False, error)


def update_eligibility(path, c, receipt, request, approval):
    from update_host import hold_revision
    op, args = request
    if op == "eligibility":
        require(approval is None, "unexpected_approval")
    else:
        action = hold_action(receipt["controller"], op, args)
        try:
            hold_revision(None, action)
        except ValueError:
            require(False, "invalid_hold_action")
    current = ask(c, receipt, "eligibility")
    require(current.get("state") != "unsupported", "unsupported_host")
    require(current.get("state") != "missing", "upgrade_factory_first")
    check_decision(current, receipt["controller"])
    if op == "eligibility":
        return dict(name=path.name, eligibility=current, **hold_advice(current))

    def proposal(previous):
        return dict(name=path.name, config=receipt["config"], instance=receipt["instance"], previous=previous,
                    action=action, effect="Decline new automatic releases, including fixes. Work and rollback pins "
                    "stay as they are. A pending hold does not confirm isolation. An admitted install may finish."
                    if op == "hold" else "End this eligibility hold. Existing update choices and rollback pins remain.")

    previous = current["revision"]
    plan = proposal(previous)
    digest = sha(encode(plan))
    if approval is None:
        require((current["state"] == "released") == (op == "hold"), "hold_already_set_or_absent")
        require(action["until"] is None or action["until"] > datetime.now(timezone.utc).timestamp(),
                "hold_deadline_passed")
        return dict(name=path.name, proposal=plan, plan_sha256=digest, eligibility=current)
    if approval != digest:
        # Same decision after a lost reply. Complete any interrupted sync without creating a second decision.
        require(current.get("action") == action and "previous" in current
                and approval == sha(encode(proposal(current["previous"])))
                and previous == hold_revision(current["previous"], action), "approval_mismatch")
        previous = current["previous"]
    change = dict(previous=previous, action=action)
    revision = hold_revision(previous, action)
    result = ask(c, receipt, "set-eligibility " + encode(change).hex())
    final = ask(c, receipt, "eligibility")
    for r in (result, final):
        check_decision(r, receipt["controller"])
        require(r["revision"] == revision and r["previous"] == previous, "hold_unconfirmed")
    return dict(name=path.name, eligibility=final, **hold_advice(final))


def updates(path, c, a):
    receipt = read(path / "deployment.json")
    require(receipt["config"] == sha(encode(c)) and receipt["name"] == path.name and receipt.get("controller"),
            "run_factory_status")
    request = hold_request(a)
    if request:
        return update_eligibility(path, c, receipt, request, a.approve)
    if getattr(a, "windows", None) is not None:
        require(not (a.on or a.off), "conflicting_update_options")
        return update_windows(path, c, receipt, a)
    require(a.approve is None or a.on or a.off, "choose_on_or_off")
    if not (a.on or a.off):
        row = ask(c, receipt, "status")
        return dict(name=path.name, updates=row, **hold_advice(row.get("eligibility", {})))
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
