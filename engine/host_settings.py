"""What the place that hosts the code enforces, read by the factory with the access it already has.

These are facts that no file shows and no person should have to look up. They also change without a commit,
so each one has the time it was read and ends as evidence when nobody could read it again. The factory never
changes a setting and never asks for wider access. What it may not see is unreadable, never off.

The names are about the need and the same for every host. To add a host, add a reader.
"""
from urllib.parse import quote

import delivery_checks
import github_actions
from core import Error, canonical, digest, now, require

KIND = "host_settings"
DAY = 86400
GOOD = 7 * DAY
# Each setting with the question it speaks to.
SETTINGS = {
    "merge.checks": ("The checks that must pass before a merge to the main branch", "shipping.gate"),
    "merge.skip": ("Who can merge although such a check failed", "shipping.gate"),
    "merge.approvals": ("At least how many others must approve before a merge to the main branch", "review.independent"),
    "secrets.scan": ("Whether the host looks for credentials in the code", "secrets.new"),
    "secrets.push": ("Whether the host refuses a push that holds a credential", "secrets.new"),
    "dependencies.alerts": ("Whether the host reports known holes in dependencies", "security.dependencies"),
}
# A refusal is an answer: this connection may not see it. Anything else can be a bad moment, so the last reading stays.
REFUSED = ("github_denied", "github_permissions", "http_401", "http_403", "http_404", "github_target_changed")


def _may_not(why):
    return dict(readable=False, why=why)


def _is(value):
    return dict(readable=True, value=value)


def _name(text):
    """A name somebody gave a check. One that looks like a key would also keep the agent's container from starting."""
    return f"[redacted check {digest(text)[:12]}]" if delivery_checks.SECRET.search(text.encode()) else github_actions.reported_name(text)


# Rules that are no check, so they say nothing about what must pass before a merge.
_NO_CHECK = frozenset("""branch_name_pattern commit_author_email_pattern commit_message_pattern committer_email_pattern copilot_code_review creation
deletion file_extension_restriction file_path_restriction max_file_path_length max_file_size merge_queue non_fast_forward pull_request
required_linear_history required_signatures tag_name_pattern update""".split())


def _needed(rule):
    """What must pass before a merge because of this rule. None when this kind of rule is not known here."""
    kind, more = rule["type"], rule.get("parameters") or {}
    if kind == "required_status_checks":
        return {x["context"] for x in more["required_status_checks"]}
    if kind == "workflows":
        return {"workflow " + x["path"] for x in more["workflows"]}
    if kind == "code_scanning":
        return {"code scanning by " + x["tool"] for x in more["code_scanning_tools"]}
    if kind == "required_deployments":
        return {"deployment to " + name for name in more["required_deployment_environments"]}
    if kind == "code_quality":
        return {"code quality"}
    return set() if kind in _NO_CHECK else None


def _github(c, app):
    branch = quote(app["branch"], safe="")
    target = github_actions.get(c, app, "/branches/" + branch, "contents")
    rules = github_actions.pages(c, app, "/rules/branches/" + branch, "contents")
    require(isinstance(target, dict) and target.get("name") == app["branch"] and type(target.get("protected")) is bool,
            "github_target_changed")
    classic = target.get("protection") or {}
    needed = classic.get("required_status_checks") or {}
    enforced = needed.get("enforcement_level", "off") != "off"
    old = {*(needed.get("contexts") or []), *(x["context"] for x in needed.get("checks") or [])} if enforced else set()
    asked = [_needed(rule) for rule in rules]
    new, unknown = set().union(*filter(None, asked)), None in asked
    result = {"merge.checks": _is(sorted({_name(name) for name in old | new})[:50])}
    if unknown and not old | new:
        result = {name: _may_not("The host has a kind of rule here that the factory does not know") for name in ("merge.checks", "merge.skip")}
    elif new or unknown or not old:
        # The list of those who may go around a rule is shown only to people who can change the rule.
        result["merge.skip"] = _may_not("The host does not show this connection who can skip its rules") if new or unknown else _is("everybody")
    else:
        result["merge.skip"] = _is("administrators" if needed["enforcement_level"] == "non_admins" else "nobody")
    approvals = [r["parameters"].get("required_approving_review_count", 0) for r in rules if r["type"] == "pull_request"]
    if any(approvals) or not target["protected"] or not classic.get("enabled", target["protected"]):
        result["merge.approvals"] = _is(max(approvals, default=0))
    else:
        result["merge.approvals"] = _may_not("The host does not show this connection the reviews that its branch protection asks for")
    return result


READERS = {"github_app": _github}


def key(project, repo):
    return canonical([project, repo])


def _connection(c, project, repo):
    """The connection that may already read this repository. None when there is none."""
    for kind in READERS:
        for app in sorted(c.all(kind), key=lambda row: row["id"]):
            if (app["project"], app["repo"]) == (project, repo) and app["enabled"] and "contents" in app["github"]["permissions"]:
                return kind, app
    return None


def read(c, p, repo):
    """Read one repository's settings again and keep what was seen. A failure is kept too and stops nothing."""
    found, name = _connection(c, p["id"], repo), key(p["id"], repo)
    old = c.get(KIND, name, {})
    if not found:
        return old
    kind, app = found
    row = dict(old, project=p["id"], repo=repo, tried=now(), connection=[app["id"], app["rev"]])
    try:
        row.update(settings=READERS[kind](c, app), read=now(), problem=None)
    except (Error, KeyError, TypeError, ValueError, AttributeError) as e:
        code = e.code if isinstance(e, Error) else "invalid_response"
        row["problem"] = code
        if code in REFUSED:
            row.update(settings={}, read=now())
    return c.put(KIND, name, row)


def _due(c, p, repo, age=0):
    found = _connection(c, p["id"], repo)
    row = c.get(KIND, key(p["id"], repo), {})
    return bool(found) and (row.get("connection") != [found[1]["id"], found[1]["rev"]] or row["tried"] <= now() - age)


def refresh(c, p):
    """Before somebody examines the project. When the host has a bad moment, the others would only wait for it too."""
    for repo in sorted(p["mirrors"]):
        if _due(c, p, repo) and read(c, p, repo)["problem"] not in (None, "invalid_response", *REFUSED):
            return


def schedule(c):
    """Once a day for a project that somebody examines. One repository for each pass."""
    examined = {row["project"] for row in c.all("guardrail_look")}
    for p in [p for p in c.all("project") if p["id"] in examined]:
        for repo in sorted(p["mirrors"]):
            if _due(c, p, repo, DAY):
                read(c, p, repo)
                return


def current(c, p):
    """Every setting of every repository as it was last seen, or why it cannot be seen."""
    result = {}
    for repo in sorted(p["mirrors"]):
        row = c.get(KIND, key(p["id"], repo), {})
        connected = _connection(c, p["id"], repo)
        for name in SETTINGS:
            if not connected:
                seen = _may_not("The factory is not connected to the host of this repository")
            elif "settings" not in row:
                seen = _may_not("The host could not be read yet")
            else:
                seen = row["settings"].get(name) or _may_not("The factory's connection may not read this")
            result[repo, name] = dict(seen, at=row.get("read", 0), until=row.get("read", 0) + GOOD)
    return result


def _counts(row):
    return row["readable"] and now() < row["until"]


def shown(settings):
    """For the agent that examines the project. What is unreadable is said once for each reason."""
    repos = {}
    for (repo, name), row in settings.items():
        place = repos.setdefault(repo, dict(settings=[], unreadable={}))
        if _counts(row):
            place["settings"].append(dict(setting=name, about=SETTINGS[name][0], value=row["value"], read=row["at"]))
        else:
            place["unreadable"].setdefault("It was read too long ago" if row["readable"] else row["why"], []).append(name)
    return repos


def leads(settings):
    """A setting that is on can answer a question that nobody could answer before."""
    found = {}
    for (repo, name), row in settings.items():
        if _counts(row) and row["value"] and name != "merge.skip":
            found.setdefault(SETTINGS[name][1], {}).setdefault(name, set()).add(repo)
    return found


def kept(settings):
    """What an agent was shown. Its report is held against this, not against what the host says by then."""
    return [dict(repo=repo, setting=name, value=row["value"]) for (repo, name), row in settings.items() if _counts(row)]


def was(rows):
    return {(row["repo"], row["setting"]): dict(readable=True, value=row["value"], until=now() + 1) for row in rows}


def seen(shown, item):
    """An agent that looks names only the setting. The value is the one it was shown, and none when it saw none."""
    place = item.get("repo"), item.get("setting")
    return dict(item, value=shown.get(place, {}).get("value") if all(isinstance(x, str) for x in place) else None)


def cite(settings, item):
    """Accept a setting as evidence if it still says what was seen. An older version reads the record as a dated result."""
    row = settings.get((item["repo"], item["setting"])) if isinstance(item["repo"], str) and isinstance(item["setting"], str) else None
    require(row, "invalid_evidence", "repo and setting are those listed under host in questions.json.")
    require(_counts(row), "setting_unreadable", row.get("why") or "It was read too long ago.")
    require(digest(item["value"]) == digest(row["value"]), "stale_source", "This setting does not say that now. Look at it again.")
    # The name is there a second time as `id`, because an older version tells two findings apart by that.
    return dict({k: v for k, v in item.items() if k != "value"}, id=item["setting"],
                mark=digest(row["value"]), at=row["at"], until=row["until"], caught="nothing")


def observe(settings, item):
    """What a cited setting says now: its status and what the report shows."""
    row = settings.get((item["repo"], item["setting"]), _may_not(None))
    public = {k: item[k] for k in ("kind", "repo", "setting", "runs") if k in item}
    if not row["readable"]:
        return "unavailable", dict(public, **({"detail": row["why"]} if row["why"] else {}))
    public.update(value=row["value"], at=row["at"])
    return "expired" if now() >= row["until"] else "holds" if digest(row["value"]) == item["mark"] else "changed", public
