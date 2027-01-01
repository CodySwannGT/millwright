"""A check that can never pass, whatever a change does.

A program that only ends without an error proves nothing: at least one case has to be seen. Some checks never show one. An
agent cannot repair the project's checks, so a ticket spends one try on that at most. It goes on by itself once they are right.
"""

import delivery_checks
import faults

CAUSE = "check_never_passes"
WHY = dict(
    no_cases="it does not say which cases it has to show. Name them in cases, or say in minimum how many there have to be",
    unreadable="its command shows no cases, whatever it says. python3 -m unittest does, and so does a program given to "
               "python3 -c that calls report_case(name, result) with a result from something it has read into a variable. Anything else "
               "can run elsewhere and report through remote_checks")


def of(policy):
    """These checks of a policy, each with the reason."""
    found = []
    for check in policy.get("checks", []):
        if not isinstance(check, dict) or "id" not in check or "argv" not in check:
            continue
        reason = ("unreadable" if not delivery_checks.adapter(check["argv"])
                  else None if check.get("cases") or check.get("minimum") else "no_cases")
        if reason:
            found.append(dict(check=check["id"], reason=reason, next=WHY[reason]))
    return found


def told(project):
    """The answer to whoever sets a policy. What is stored stays as they wrote it."""
    found = of(project["policy"])
    return dict(project, never_pass=found) if found else project


def held(c, t):
    """Those that this ticket's change met and did not pass."""
    return _met(c.need("proof", t["candidate"]), c.need("project", t["project"])["policy"])


def _met(proof, policy):
    return [row for row in of(policy) if row["check"] in _left(proof)]


def _left(proof):
    return {test["rule"]: test["state"] for test in proof.get("tests", []) if test["state"] != "passed"}


def only(proof, policy):
    """Whether nothing but such checks kept this change from passing."""
    left = _left(proof)
    return (bool(left) and left.keys() == {row["check"] for row in _met(proof, policy)} and set(left.values()) == {"inconclusive"}
            and proof.get("reason") in (None, "incomplete_coverage"))


def wake(c, t):
    return "correct this with project.policy: " + "; ".join(
        f"{row['check']} can never pass, because {row['next']}" for row in held(c, t)) if held(c, t) else "the next pass"


def resume(c):
    import knowledge
    import work

    for t in c.all("ticket"):
        if t["state"] != "suspended" or t["cause"] != CAUSE:
            continue
        with faults.apart(c, "ticket", t["id"]):
            if held(c, t):
                continue
            last = c.need("attempt", t["last_attempt"])
            # The change is finished. It needs no agent again, unless what it had to keep to has changed as well.
            finished = (t.get("checkpoint") and last["version"] == t.get("version", 0)
                        and last["intent"] == knowledge.pins(c, t))
            work.transition(c, t, "ready", "the project's checks can pass now", spared=work.spare(c, t, last["id"]),
                            **({"drafted": t["checkpoint"]} if finished else {}))
