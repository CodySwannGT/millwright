"""Optional Rex sessions for watching a deployed factory and asking it questions."""

from factory_common import Invalid, encode, read, require, save, sha
from factory_control import probe, remote

FIELDS = {"observe": True, "converse": ""}
EFFECTS = {
    "observe": "Keep a read-only live view of admissions, work, questions and events in the Rex session named factory.",
    "converse": "Keep a Rex session named ask. A sealed container without a terminal, repository or built-in tools "
                "uses the selected agent's stored login and subscription for each question. It can read factory state "
                "and propose a pause, resume or answer. Only the operator can approve one, in that session.",
}
NEXT = {
    "not_installed": ("agent", "blocked", "Preview and apply the console again with factory console."),
    "unsupported_release": ("agent", "blocked", "Upgrade the factory, then apply the console again."),
    "view_missing": ("agent", "blocked", "Check millwright-console.service and the Rex session named factory."),
    "view_stale": ("agent", "blocked", "Check the controller. The live view has stopped updating."),
    "wrong_controller": ("agent", "blocked", "Compare the view's controller with this factory before using it."),
    "session_missing": ("agent", "blocked", "Check millwright-console.service and the Rex session named ask."),
    "agent_login_required": ("human", "partial", "Sign in with millwright login --factory {name} --anthropic."),
    "conversation_unverified": ("agent", "unknown", "Run millwright factory console {name} --check. It asks one test "
                                                    "question on the agent's subscription."),
}


def settings(raw, agents):
    require(isinstance(raw, dict) and set(raw) <= set(FIELDS), "invalid_console_config")
    config = dict(FIELDS, **raw)
    require(type(config["observe"]) is bool and config["converse"] in ("", "claude"), "invalid_console_config")
    require(config["observe"] or config["converse"], "select_observe_or_converse")
    require(not config["converse"] or config["converse"] in agents, "agent_not_selected")
    return config


def selected(path):
    file = path / "console.json"
    return read(file)["options"] if file.exists() else None


def release():
    from console_host import release
    return release()


def access(path, c):
    file = path / "access.json"
    return c["rex"] or (file.exists() and read(file)["options"].get("rex") is True)


def console(path, c, a):
    require(c["provider"] == "aws", "aws_only")
    receipt = read(path / "deployment.json")
    require(receipt["config"] == sha(encode(c)) and receipt["name"] == path.name and receipt.get("controller"),
            "run_factory_status")
    file, previous = path / "console.json", selected(path)
    if a.check:
        require(not a.approve, "check_needs_no_approval")
        require(previous and previous["converse"], "converse_not_selected")
        options, mode = previous, "check"
    elif a.disable:
        require(previous, "no_managed_console")
        options, mode = previous, "disable"
    else:
        options, mode = settings(read(a.config), c["agents"]), "apply"
        require(access(path, c), "rex_access_required")
        require(not previous or previous == options, "disable_existing_console_first")
    payload = dict(op="console", mode=mode, instance=receipt["controller"], options=options, release=release())
    if mode != "check":
        effects = [EFFECTS[key] for key in FIELDS if options[key]]
        plan = dict(name=path.name, mode=mode, controller=receipt["controller"], instance=receipt["instance"],
                    options=options, release=payload["release"], network="No AWS ingress, SSH or tailnet changes",
                    effect=effects if mode == "apply" else ["End both managed sessions and remove their user service."])
        digest = sha(encode(plan))
        if a.approve is None:
            return dict(proposal=plan, plan_sha256=digest)
        require(a.approve == digest, "approval_mismatch")
    if mode == "apply" and not previous:
        # An earlier release cannot install the console or withdraw it, so record nothing.
        require("console" in probe(c, receipt, options), "upgrade_factory_first")
        # Record intent first. An interrupted install can be repeated or withdrawn.
        save(file, dict(options=options))
    reply = remote(c, receipt, payload)
    state = reply.get("state")
    if state in ("release_mismatch", "rex_unavailable", "login_required", "check_failed"):
        raise Invalid("console_" + state)
    require(state == dict(apply="installed", disable="disabled", check="verified")[mode], "console_unconfirmed")
    if mode == "disable":
        file.unlink()
        return dict(name=path.name, state=state, next="" if reply.get("rex", True) else
                    "Rex did not answer. The programs have stopped, but an empty session named factory or ask can remain.")
    return dict(name=path.name, state=state, checks=reply["console"],
                next=f"Run millwright factory status {path.name}. Connect with rex and open the sessions listed by rex ls.")


def readiness(name, options, data):
    """Yield one row per capability. An unselected one is off and never holds readiness back."""
    for key in FIELDS:
        if not options or not options[key]:
            yield key, False, "not_selected", "", "none", "off", {}
            continue
        # A host on an earlier release ignores the request instead of reporting on it.
        row = data.get("console", {}).get(key) or dict(ok=False, reason="unsupported_release")
        owner, state, step = ("none", "ready", "") if row["ok"] is True else NEXT[row["reason"]]
        step = step.format(name=name)
        extra = {"last_test": row["last_test"]} if "last_test" in row else {}
        yield key, row["ok"] is True, row["reason"], step, owner, state, extra
