"""Optional Rex sessions for watching a deployed factory, asking it questions and working on it directly."""

from factory_common import Invalid, encode, read, require, save, sha
from factory_control import probe, remote

DIRECT = {"claude_session": "claude", "codex_session": "codex"}
FIELDS = {"observe": True, "converse": "", **dict.fromkeys(DIRECT, False)}
# The template selects every session. An owner removes the unwanted ones, and the preview states what each can do.
COMPLETE = {"observe": True, "converse": "claude", **dict.fromkeys(DIRECT, True)}
EFFECTS = {
    "observe": "Keep a read-only live view of admissions, work, questions and events in the Rex session named factory.",
    "converse": "Keep a Rex session named ask. A sealed container without a terminal, repository or built-in tools "
                "uses the selected agent's stored login and subscription for each question. It can read factory state "
                "and propose a pause, resume or answer. Only the operator can approve one, in that session.",
    **{key: f"Keep {agent} open in a Rex session named {agent}. It runs on the host as the factory's owner, which "
            "amounts to administrator access. It starts in automatic approval, where the agent's own reviewer "
            "allows routine actions. It updates to its publisher's latest version whenever it opens. It uses its own "
            "sign-in and subscription. "
            "Millwright adds no approval step there, and an agent there could also answer a prompt in ask. Its own "
            "processes are limited to a quarter of the host's memory."
       for key, agent in DIRECT.items()},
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
    **{key + "_missing": ("agent", "blocked", f"Check millwright-console.service and the Rex session named {agent}.")
       for key, agent in DIRECT.items()},
    **{key + "_closed": ("human", "partial", f"Open the Rex session named {agent} and press Enter.")
       for key, agent in DIRECT.items()},
    **{key + "_unverified": ("agent", "unknown", f"Check that {agent} runs on the host, then read the status again.")
       for key, agent in DIRECT.items()},
    **{key + "_sign_in": ("human", "partial", f"Open the Rex session named {agent} and sign in there.")
       for key, agent in DIRECT.items()},
}


def settings(raw, agents):
    require(isinstance(raw, dict) and set(raw) <= set(FIELDS), "invalid_console_config")
    config = dict(FIELDS, **raw)
    require(all(type(config[k]) is bool for k in ("observe", *DIRECT)) and config["converse"] in ("", "claude"),
            "invalid_console_config")
    require(any(config.values()), "select_a_session")
    used = {config["converse"]} - {""} | {agent for key, agent in DIRECT.items() if config[key]}
    require(used <= set(agents), "agent_not_selected")
    # Leave out unselected direct sessions, so records and digests from 1.37 still match.
    return {key: value for key, value in config.items() if value or key not in DIRECT}


def selected(path):
    from console_host import merge
    file = path / "console.json"
    return merge(read(file)) if file.exists() else None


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
        effects = [EFFECTS[key] for key in FIELDS if options.get(key)]
        plan = dict(name=path.name, mode=mode, controller=receipt["controller"], instance=receipt["instance"],
                    options=options, release=payload["release"], network="No AWS ingress, SSH or tailnet changes",
                    effect=effects if mode == "apply" else ["End the managed sessions, including any open conversation, and remove their user service."])
        digest = sha(encode(plan))
        if a.approve is None:
            return dict(proposal=plan, plan_sha256=digest)
        require(a.approve == digest, "approval_mismatch")
    if mode == "apply" and not previous:
        # An earlier release cannot install the console or withdraw it, so record nothing.
        require(probe(c, receipt, options).get("console", {}).keys() >= {k for k in options if options[k]},
                "upgrade_factory_first")
        # Record intent first. An interrupted install can be repeated or withdrawn.
        from console_host import split
        save(file, split(options))
    reply = remote(c, receipt, payload)
    state = reply.get("state")
    if state in ("release_mismatch", "rex_unavailable", "login_required", "check_failed"):
        raise Invalid("console_" + state)
    require(state == dict(apply="installed", disable="disabled", check="verified")[mode], "console_unconfirmed")
    if mode == "disable":
        # Release 1.37 reports success without ending a session it does not know.
        require({k for k in DIRECT if options.get(k)} <= set(reply.get("ended", ())), "upgrade_factory_first")
        file.unlink()
        return dict(name=path.name, state=state, next="" if reply.get("rex", True) else
                    "Rex did not answer. The programs have stopped, but an empty managed session can remain.")
    return dict(name=path.name, state=state, checks=reply["console"],
                next=f"Run millwright factory status {path.name}. Connect with rex and open the sessions listed by rex ls.")


def readiness(name, options, data):
    """Yield one row per capability. An unselected one is off and never holds readiness back."""
    for key in FIELDS:
        if not options or not options.get(key):
            yield key, False, "not_selected", "", "none", "off", {}
            continue
        # A host on an earlier release ignores the request instead of reporting on it.
        row = data.get("console", {}).get(key) or dict(ok=False, reason="unsupported_release")
        owner, state, step = ("none", "ready", "") if row["ok"] is True else NEXT[row["reason"]]
        step = step.format(name=name)
        extra = {"last_test": row["last_test"]} if "last_test" in row else {}
        yield key, row["ok"] is True, row["reason"], step, owner, state, extra
