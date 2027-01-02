"""Bind one GitHub App installation to an enrolled repository. Owner operations only."""

import http.client
import json
from pathlib import Path
import re
import sys

import trackers
from core import ROOT, Error, canonical, digest, now, require, safe
from operations import GITHUB_APP as OPS

ORIGIN = "https://api.github.com"
ACTIONS = {"sync", "issues", "reports", "fetch", "publish", "checks", "merge", "attempts", "pipeline"}


def permissions(actions):
    require(isinstance(actions, list) and actions and all(isinstance(x, str) for x in actions)
            and len(actions) == len(set(actions)) and set(actions) <= ACTIONS
            and (not {"issues", "reports"}.intersection(actions) or "sync" in actions)
            and ("publish" not in actions or "fetch" in actions)
            and ("pipeline" not in actions or "publish" in actions)
            and ("merge" not in actions or {"publish", "checks"} <= set(actions)), "invalid_github_actions")
    result = {}
    if "checks" in actions:
        result.update(contents="read", pull_requests="read", checks="read", statuses="read")
    if "sync" in actions:
        result["issues"] = "write" if {"issues", "reports"}.intersection(actions) else "read"
    if "fetch" in actions:
        result["contents"] = "read"
    if "attempts" in actions:
        result.update(contents="read", actions="read")
    if "publish" in actions:
        result.update(contents="write", pull_requests="write")
    if "pipeline" in actions:  # Only together with the owner's setting, and only for a change that needs it. See publication.right.
        result["workflows"] = "write"
    return result


def repository(p, repo):
    source = p.get("dependencies", {}).get("sources", {}).get(repo, {})
    name = source.get("repo")
    require(repo in p["mirrors"] and isinstance(name, str) and
            re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,38}/[a-zA-Z0-9_.-]{1,100}", name)
            and ".." not in name and not name.endswith(("/.", ".git"))
            and source.get("url") == f"https://github.com/{name}.git"
            and source.get("branch") == p["branch"]
            and type(source.get("id")) is int and source["id"] > 0, "enrolled_github_repository_required")
    return source


def work_item(c, ticket, repo):
    """Only a synchronized issue on this enrolled repository can supply a trailer."""
    if not (ticket.get("source") == "github" or ticket.get("own_issue")) or not isinstance(ticket.get("external"), str):
        return ""
    project, external = ticket["project"], ticket["external"]
    ident, _, number = external.partition("/")
    key = digest([project, external])
    link = c.get("source", key)
    if not (link and (ticket.get("own_issue") or key == ticket.get("dedup")) and link["ticket"] == ticket["id"]
            and link["external"] == external and link["route"] == ident
            and link["revision"] == ticket.get("tracker_revision") and re.fullmatch("[1-9][0-9]*", number)):
        return ""
    route = c.get("route", ident, {})
    app = c.get("github_app", ident)
    if not (app and route.get("github_app") == ident and route["provider"] == "github"
            and route["project"] == app["project"] == project and app["repo"] == repo
            and route["target"] == app["repository"] and route["origin"] == ORIGIN):
        return ""
    source = repository(c.need("project", project), repo)
    require((source["id"], source["repo"]) == (app["repository_id"], app["repository"]), "github_target_changed")
    return f"Work-Item: {source['repo']}#{number}"


def installation_pin(config, grants):
    """An installation may serve several repositories. The binding grants govern token issuance."""
    if "installation_permissions" not in config:
        return {}
    directory = str(ROOT / "scripts")
    if directory not in sys.path:
        sys.path.append(directory)
    from gateway_github import installation_allows

    pin = config["installation_permissions"]
    require(installation_allows(pin, grants), "invalid_github_permissions")
    return dict(installation_permissions=pin)


def gateway(path, request=None):
    # The trust anchor and subject belong to the controller operator. No project lookup.
    directory = str(ROOT / "scripts")
    if directory not in sys.path:
        sys.path.append(directory)
    import gateway_host
    import gateway_remote
    from factory_common import Invalid, private, unique

    try:
        private(path.parent)
        config = json.loads(gateway_host.protected(path), object_pairs_hook=unique)
        require(config.get("kind") == "mtls" and set(config) == {
            "kind", "address", "port", "certificate", "subject"}, "dedicated_mtls_client_required")
        gateway_remote.endpoint(config)
        peer = gateway_host.protected(path.parent / "client.pem")
        identity = digest([config, digest(peer)])
        if request is None:
            return identity
        require(identity == request.pop("identity"), "gateway_identity_changed")
        reply = gateway_remote.exchange(path, request)
        if reply == dict(ok=False, reason="gateway_github_policy_expiring"):
            raise Error("github_policy_expiring")
        require(reply.get("ok") is True, "github_credential_unavailable")
        result = reply["result"]
        require(type(result["expires"]) is int and now() + 5 < result["expires"] <= now() + 3700
                and isinstance(result["token"], str) and re.fullmatch("[!-~]{1,8192}", result["token"]),
                "github_credential_unavailable")
        return result
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError, Invalid):
        raise Error("github_credential_unavailable") from None


def token(c, app, wanted):
    require(c.role == c.actor == "owner" and app["enabled"], "github_denied")
    source = repository(c.need("project", app["project"]), app["repo"])
    require((source["repo"], source["id"], source["branch"]) ==
            (app["repository"], app["repository_id"], app["branch"]), "github_target_changed")
    granted = app["github"]["permissions"]
    require(wanted and all(value in ("read", "write") and key in granted
                           and (value == "read" or granted[key] == "write")
                           for key, value in wanted.items()), "github_permissions")
    # Context lifetime is one RPC. Do not persist tokens in grants, events, receipts or Git config.
    cache = vars(c).setdefault("_github_tokens", {})
    key = digest([app, wanted])
    if cache.get(key, {}).get("expires", 0) < now() + 65:
        cache[key] = gateway(Path(app["gateway"]), dict(
            op="github-token", operation=app["operation"], github=app["github"], permissions=wanted,
            project=app["project"], instance=c.instance, identity=app["identity"]))
        c.event("github.access", app["id"], dict(project=app["project"], repository=source["id"],
                                                  permissions=wanted, expires=cache[key]["expires"]))
    return cache[key]["token"]


def api(c, app, method, path, permissions, body=None):
    require(method in ("GET", "POST", "PUT", "PATCH", "DELETE") and
            (path == "" or path.startswith("/") and not path.startswith("//"))
            and ".." not in path and "#" not in path and "\\" not in path, "github_path")
    return _send(token(c, app, permissions), method, "/repos/" + app["repository"] + path, body)


def graphql(c, app, query, variables, permissions):
    """Read what would take hundreds of REST requests. The credential is read only and issued for this repository."""
    require(query.startswith("query(") and permissions and set(permissions.values()) == {"read"}, "github_read_only")
    return _send(token(c, app, permissions), "POST", "/graphql", dict(query=query, variables=variables))


def _send(auth, method, path, body=None):
    conn = http.client.HTTPSConnection("api.github.com", timeout=20)
    try:
        headers = {"Authorization": "Bearer " + auth, "Accept": "application/vnd.github+json",
                   "User-Agent": "Millwright", "Content-Type": "application/json"}
        data = canonical(body).encode() if body is not None else None
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        # GitHub also says 403 when somebody asked too often. That says nothing about what this connection may see.
        often = response.status == 403 and (response.getheader("retry-after") or response.getheader("x-ratelimit-remaining") == "0"
                                            or b"rate limit" in response.read(1 << 16).lower())
        require(200 <= response.status < 300, "http_429" if often else "http_" + str(response.status))
        raw = response.read((4 << 20) + 1)
        require(len(raw) <= 4 << 20, "oversize")
        return json.loads(raw)
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        raise Error("github_unavailable") from None
    finally:
        conn.close()


def probe(c, app):
    key = next(iter(sorted(app["github"]["permissions"])))
    result = api(c, app, "GET", "", {key: "read"})
    require(isinstance(result, dict) and result.get("id") == app["repository_id"]
            and result.get("full_name") == app["repository"] and not result.get("archived")
            and not result.get("disabled") and result.get("default_branch") == app["branch"]
            and ("sync" not in app["actions"] or result.get("has_issues") is True), "github_target_changed")
    return dict(available=True, repository=app["repository"], repository_id=app["repository_id"])


def issue_scope(project, args, old):
    """Resolve the project default once. Upgrades and unrelated edits retain the binding's scope."""
    syncing = "sync" in args["actions"]
    require(type(args.get("hosted", False)) is bool and (not args.get("hosted") or syncing),
            "invalid_hosted_tracker")
    previous = old.get("label")
    if "label" in args:
        label = args["label"]
        require(syncing and isinstance(label, str)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_ .:-]{0,49}", label), "invalid_github_label")
    if not syncing:
        require("issue_ownership" not in args, "invalid_issue_ownership")
        # Remember the last selection when sync is temporarily turned off.
        if not previous and "issue_ownership" not in old:
            return {}
    if previous or "sync" in old.get("actions", ()) or "issue_ownership" in old:
        default = "shared" if previous else "factory"
    else:
        default = project.get("issue_ownership", "factory")
    choice = args.get("issue_ownership", "shared" if "label" in args else default)
    require(choice in ("factory", "shared") and (choice == "shared" or "label" not in args),
            "invalid_issue_ownership")
    return dict(issue_ownership=choice, label=args.get("label", previous or "millwright") if choice == "shared" else None)


def intake(app):
    if "sync" not in app["actions"]:
        return {}
    return dict(issue_ownership="shared" if app.get("label") else "factory", label=app.get("label"))


def required_success(value):
    """An owner can require actual successful check runs from named GitHub Apps."""
    from signals import clean

    require(isinstance(value, dict) and len(value) <= 100 and all(
        isinstance(name, str) and 0 < len(name) <= 255 and name == clean(name)
        and type(source) is int and 0 < source < 2**63 for name, source in value.items()
    ), "invalid_github_evidence")
    return dict(value)


def required_steps(value, protection):
    """Optional evidence about particular jobs. Keep unrelated checks on Checks read only."""
    from signals import clean

    require(isinstance(value, dict) and value.keys() <= protection.keys(), "invalid_github_evidence")
    for name, steps in value.items():
        require(isinstance(steps, list) and 0 < len(steps) <= 24 and all(
            isinstance(s, str) and 0 < len(s) <= 255 and clean(s) == s for s in steps
        ) and len(set(steps)) == len(steps), "invalid_github_evidence")
    return {name: sorted(value[name]) for name in sorted(value)}


def evidence_policy(config, old, grants):
    """Use the same authorization preview in registration and controller setup."""
    positive = required_success(config.get("required_success", old.get("required_success", {})))
    steps = required_steps(config.get("required_steps", old.get("required_steps", {})), positive)
    if steps and "checks" in config["actions"]:
        grants["actions"] = "read"
    return positive, steps


def plan(c, a):
    keys = {"id", "project", "repo", "app_id", "installation_id", "gateway", "operation", "actions"}
    require(keys <= set(a) <= keys | {"approve", "label", "issue_ownership", "hosted", "installation_permissions",
                                            "required_success", "required_steps"}, "invalid_github_config")
    p = c.need("project", safe(a["project"]))
    source = repository(p, safe(a["repo"]))
    for key in ("app_id", "installation_id"):
        require(type(a[key]) is int and 0 < a[key] < 2**63, "invalid_github_id")
    grants = permissions(a["actions"])
    path = Path(a["gateway"])
    require(path.is_absolute() and path.resolve() == path and
            not any(path.is_relative_to(Path(d).resolve()) for d in
                    [*p["repos"].values(), *p["mirrors"].values(), c.home / "workspaces"]),
            "private_gateway_path_required")
    ident = safe(a["id"])
    old = c.get("github_app", ident, {})
    scope = issue_scope(p, a, old)
    # A token rotation or temporarily disabling checks must not drop a review requirement.
    previous = old.get("required_success", {})
    protection, steps = evidence_policy(a, old, grants)
    if protection:
        scope["required_success"] = protection
    prior_steps = old.get("required_steps", {})
    if steps:
        scope["required_steps"] = steps
    primary = ident in trackers.of(p)
    if a.get("hosted", primary):
        require("sync" in a["actions"], "authority_conflict")
        trackers.single(c, p, dict(id=ident, provider="github", origin=ORIGIN, target=source["repo"]))
        scope["hosted"] = True
    else:
        # The only list stays, so that its tickets wait instead of starting unchecked.
        require(not primary or len(trackers.of(p)) > 1, "authority_conflict")
    if old:
        require((p["id"], source["id"], a["repo"]) ==
                (old["project"], old["repository_id"], old["repo"]), "github_binding_conflict")
    require(all(not item or item.get("github_app") == ident and old for item in
                [c.get("route", ident), c.get("git_remote", ident)]), "github_binding_conflict")
    spec = dict(app_id=a["app_id"], installation_id=a["installation_id"], repository_id=source["id"],
                repository=source["repo"], permissions=grants, **installation_pin(a, grants))
    app = dict(id=ident, project=p["id"], repo=a["repo"], branch=p["branch"], github=spec,
               repository=source["repo"], repository_id=source["id"], operation=safe(a["operation"]),
               actions=sorted(a["actions"]), gateway=str(path), enabled=True,
               identity=gateway(path) if path.is_file() else None, **scope)
    proposal = dict(app, instance=c.instance, project_revision=p["rev"], expected=old.get("rev", 0))
    if protection != previous:
        proposal["previous_required_success"] = previous
    if "reports" in app["actions"]:
        import report_writer
        proposal["report_writer"] = report_writer.registration(c, app)
    if steps != prior_steps:
        proposal["previous_required_steps"] = prior_steps
    if scope.get("hosted") and not primary and trackers.of(p):
        proposal["beside"] = trackers.of(p)  # It joins these issue lists and replaces none.
    if primary and not scope.get("hosted"):
        proposal["leaves"] = [key for key in trackers.of(p) if key != ident]  # Its tickets wait. These lists go on.
    if old and intake(old) != intake(app):
        proposal["previous_intake"] = intake(old)
    return app, dict(proposal, plan_sha256=digest(proposal))


def bind(c, app):
    ident, actions = app["id"], app["actions"]
    base = dict(project=app["project"], github_app=ident, enabled=app["enabled"])
    git = sorted(set(actions) & {"fetch", "publish"}) if app["enabled"] else []
    if git or c.get("git_remote", ident):
        ended = {} if git or not c.get("git_remote", ident).get("ended") else {"ended": True}  # Only these rights connect it again.
        c.put("git_remote", ident, dict(base, repo=app["repo"], actions=git,
              url="https://github.com/" + app["repository"] + ".git", **ended))
    names = {"issues": "issue", "publish": "pr", "sync": "sync"}
    enabled = sorted(names[k] for k in actions if k in names) if app["enabled"] else []
    if enabled or c.get("route", ident):
        from signals import save_route
        from knowledge import own_page

        hosted = app.get("hosted", False)
        project = c.need("project", app["project"])
        changed = project
        if hosted:
            if app["enabled"]:
                changed = trackers.joined(project, ident)
            # A previous selection or installation cannot attest the new primary queue.
            c.put("sync", ident, dict(complete=False, reason="tracker_binding_changed"))
        elif ident in trackers.of(project):
            changed = trackers.without(project, ident)
        require(changed == project or own_page(c, project), "unverified_manifest")
        save_route(c, dict(base, id=ident, provider="github", actions=enabled, auth="github-app",
                  enabled=bool(enabled), origin=ORIGIN, target=app["repository"], **intake(app),
                  creator="tracker", owned=True, delay="manual", cost="unknown", hosted=hosted,
                  disclosure="Only approved repository operations"))
        trackers.save(c, project, changed)


def handle(c, op, a):
    require(c.role == c.actor == "owner", "github_denied")
    if op == "github.inventory":
        project = c.need("project", safe(a["project"]))["id"]
        bindings = []
        for app in c.all("github_app"):
            if app["project"] == project:
                status = c.get("github_status", app["id"], {})
                # Report the stored token ceiling, never the wider installation or a new probe.
                granted = app["github"]["permissions"] if app["enabled"] else {}
                bindings.append(dict(id=app["id"], repo=app["repo"], actions=app["actions"], enabled=app["enabled"],
                                     revision=app["rev"], permissions=dict(granted),
                                     hosted=app.get("hosted", False),
                                     required_success=app.get("required_success", {}),
                                     required_steps=app.get("required_steps", {}),
                                     observed=status.get("updated"), last_probe=status.get("available"), **intake(app),
                                     fresh=0 <= now() - status.get("updated", 0) <= 3600
                                     and status.get("binding_revision") == app["rev"]))
        return dict(project=project, bindings=bindings)
    ident = safe(a["id"])
    if op == "github.setup":
        app, proposal = plan(c, a)
        if "approve" not in a:
            return proposal
        require(app["identity"] and a["approve"] == proposal["plan_sha256"], "github_plan_changed")
        status = probe(c, app)
        saved = c.put("github_app", ident, app, proposal["expected"])
        bind(c, saved)
        if "report_writer" in proposal:
            import report_writer
            report_writer.register(c, saved, proposal["report_writer"])
    else:
        saved = c.need("github_app", ident)
        require(saved["enabled"], "github_disabled")
        if op == "github.disable":
            removal = dict(instance=c.instance, id=ident, binding_revision=saved["rev"], disable=True,
                           repository=saved["repository"], actions=saved["actions"])
            if "approve" not in a:
                return dict(removal, plan_sha256=digest(removal))
            require(a["approve"] == digest(removal), "github_plan_changed")
            saved = c.put("github_app", ident, dict(saved, enabled=False), saved["rev"])
            bind(c, saved)
            status = dict(available=False, reason="disabled")
        else:
            require(op == "github.status" and set(a) == {"id"}, "github_status")
            try:
                status = probe(c, saved)
            except Error as exc:
                status = dict(available=False, reason=exc.code)
    return c.put("github_status", ident, dict(status, binding_revision=saved["rev"], actions=saved["actions"],
                                             **intake(saved)))


def binding(c, record):
    app = c.need("github_app", record["id"])
    require(record["github_app"] == app["id"] and app["enabled"] and record["enabled"]
            and record["project"] == app["project"], "github_disabled")
    return app


def tracker(c, route, path, body, method):
    from urllib.parse import quote, unquote
    app = binding(c, route)
    base = "/repos/" + app["repository"]
    require(route["target"] == app["repository"] and route["origin"] == ORIGIN
            and (path == base or path.startswith(base + "/")), "github_target_changed")
    suffix = path[len(base):]
    if not suffix:  # Whether everybody can read it.
        require(body is None and method in (None, "GET") and "issues" in app["actions"], "github_denied")
        return api(c, app, "GET", "", {"issues": "read"})
    label = app.get("label")
    if method == "DELETE":
        # A label that the factory put on this issue and wrote down before taking it off. Nothing else can be deleted.
        one = re.fullmatch(r"/issues/(\d+)/labels/([^/?#]+)", suffix)
        require(body is None and "issues" in app["actions"] and one, "github_denied")
        ticket = c.get("source", digest([route["project"], route["id"] + "/" + one[1]]), {}).get("ticket")
        require(ticket and unquote(one[2]) in (c.get("ticket_voice", ticket, {}).get("leaving") or ()), "github_denied")
        return api(c, app, "DELETE", suffix, {"issues": "write"})
    if re.fullmatch(r"/pulls\?state=all&head=[\w.-]+:agent/[\w.-]+&per_page=100", suffix):
        require("publish" in app["actions"] and body is None and method in (None, "GET"), "github_denied")
        return api(c, app, "GET", suffix, {"pull_requests": "read"})
    if one := re.fullmatch(r"/pulls/(\d+)", suffix):
        require("publish" in app["actions"], "github_denied")
        if body is None:
            require(method in (None, "GET"), "github_denied")
            return api(c, app, "GET", suffix, {"pull_requests": "read"})
        # Only a pull request that the factory opened here, and of that only the text.
        marker = re.search(" mw-([a-f0-9]{64})", str(body.get("body")))
        own = c.get("effect", marker[1], {}) if marker else {}
        require(method == "PATCH" and set(body) == {"body"} and own.get("action") == "pr" and own["route"] == route["id"]
                and own["state"] == "delivered" and own.get("number") == int(one[1]), "github_denied")
        return api(c, app, "PATCH", suffix, {"pull_requests": "write"}, body)
    if method == "PATCH":
        # Only an issue that the factory opened, and only once its work is done.
        import ticket_issue
        one = re.fullmatch(r"/issues/(\d+)", suffix)
        require(body == ticket_issue.CLOSED and "issues" in app["actions"] and one, "github_denied")
        t = c.get("ticket", c.get("source", digest([route["project"], route["id"] + "/" + one[1]]), {}).get("ticket") or "", {})
        require(t.get("own_issue") and t["state"] == "completed", "github_denied")
        return api(c, app, "PATCH", suffix, {"issues": "write"}, body)
    if body is None:
        one = re.fullmatch(r"/issues/\d+(/comments\?per_page=100(&page=\d+)?)?", suffix)
        require(method in (None, "GET") and "sync" in app["actions"] and (one or suffix.startswith("/issues?")),
                "github_denied")
        if one:
            return api(c, app, "GET", suffix, {"issues": "read"})
        if label:
            suffix += "&labels=" + quote(label, safe="")
        return api(c, app, "GET", suffix, {"issues": "read"})
    require(method in (None, "POST"), "github_denied")
    if re.fullmatch(r"/issues/\d+/labels", suffix) and "issues" in app["actions"]:
        return api(c, app, "POST", suffix, {"issues": "write"}, body)
    if suffix == "/issues" and "issues" in app["actions"]:
        if label:
            body = dict(body, labels=[label])
        return api(c, app, "POST", suffix, {"issues": "write"}, body)
    require(suffix == "/pulls" and "publish" in app["actions"], "github_denied")
    # A separate token pushed the branch. This one needs to resolve both private refs.
    return api(c, app, "POST", suffix, {"contents": "read", "pull_requests": "write"}, body)
