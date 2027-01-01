"""Project inventory, sourced knowledge and revision-bound intent."""

import ast
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import deque
from contextlib import nullcontext
from pathlib import Path

import credential_text
import index_rows
import intent
import known
import project_extend
import prose
import scopes
from core import Error, canonical, digest, now, require, safe, uid
from operations import KNOWLEDGE as OPS


def git(path, *args, binary=False):
    env = dict(
        PATH=os.getenv("PATH"),
        HOME="/nonexistent",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        GIT_ALLOW_PROTOCOL="file",
        LC_ALL="C",
    )
    p = subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            # A backup or custody check may begin as soon as the writer
            # returns. Keep automatic housekeeping within this Git command.
            "-c",
            "maintenance.autoDetach=false",
            "-c",
            "gc.autoDetach=false",
            "-c",
            "user.name=Millwright",
            "-c",
            "user.email=local@millwright.invalid",
            "-C",
            str(path),
            *args,
        ],
        capture_output=True,
        env=env,
        timeout=60,
    )
    require(p.returncode == 0, "git_failed", args[0])
    return p.stdout if binary else p.stdout.decode(errors="replace").strip()


def page_text(kind, obj):
    return (
        "# "
        + kind
        + " · "
        + obj["id"]
        + "\n\n"
        + obj.get("meaning", obj.get("problem", ""))
        + "\n\n```json\n"
        + json.dumps(obj, indent=2, sort_keys=True)
        + "\n```\n"
    )


def curate(c, kind, obj, root=None):
    root = root or c.home / "intelligence"
    if not (root / ".git").is_dir():
        git(root, "init", "-b", "main")
    path = root / safe(obj["project"]) / safe(kind)
    path.mkdir(parents=True, exist_ok=True)
    file = path / (safe(obj["id"]) + ".md")
    file.write_text(page_text(kind, obj))
    git(root, "add", "--", str(file))
    git(root, "commit", "--allow-empty", "-qm", kind + " " + obj["id"], "--", str(file))
    return obj


def own_page(c, p):
    """Whether the page of this project is one that the factory wrote, now or earlier. What somebody edited is not."""
    root = c.home / "intelligence"
    page = root / safe(p["id"]) / "project" / (safe(p["id"]) + ".md")
    if page.is_symlink() or not page.is_file() or git(root, "status", "--porcelain", "--", str(page.relative_to(root))):
        return False
    text = page.read_text()
    rows = c.db.execute("select data from events where kind='project' and id=? order by seq desc", (p["id"],))
    return any(body.get("project") and page_text("project", body) == text for row in rows if (body := json.loads(row["data"])["body"]))


def rebuild(c, project):
    """Recreate lost derived pages and history without overwriting locally edited material."""
    require(c.role == "owner", "denied")
    p = c.need("project", project)
    journal = c.call("audit.verify", {})
    root = c.home / "intelligence"
    require(not root.is_symlink(), "unsafe_directory")
    root.mkdir(mode=0o700, exist_ok=True)
    require(not (root / ".git").is_symlink(), "unsafe_directory")
    fresh = not (root / ".git").exists()
    if fresh:
        require(not any(root.iterdir()), "untracked_knowledge")
    # A complete loss affects every project sharing this private Git repository.
    # For a surviving repository restore only missing pages for this project.
    kinds = {"term", "claim", "decision", "prd", "project"}
    restored = set()
    revisions = 0
    if fresh:
        with tempfile.TemporaryDirectory(dir=c.home) as tmp:
            target = Path(tmp) / "wiki"
            target.mkdir(mode=0o700)
            for row in c.db.execute("SELECT kind,data FROM events ORDER BY seq"):
                kind = row["kind"]
                if kind not in kinds:
                    continue
                obj = json.loads(row["data"])["body"]
                if not obj.get("project") or not obj.get("id") or obj.get("deleted"):
                    continue
                curate(c, kind, obj, target)
                revisions += 1
                restored.add((obj["project"], kind, obj["id"]))
            require(revisions > 0, "missing_history")
            target.replace(root)
    else:
        for kind in sorted(kinds):
            for obj in c.all(kind):
                if obj.get("project") != project:
                    continue
                file = root / safe(project) / kind / (safe(obj["id"]) + ".md")
                require(not any(x.is_symlink() for x in (file, file.parent, file.parent.parent)), "unsafe_directory")
                if not file.exists():
                    curate(c, kind, obj)
                    restored.add((project, kind, obj["id"]))
                    revisions += 1
    result = index(c, p)
    return dict(project=project, restored=len(restored), revisions=revisions, audit=journal,
                head=git(root, "rev-parse", "HEAD"), index=result)


def inspect(path, branch):
    p = Path(path).resolve()
    require(p.is_dir(), "source_unavailable")
    head = git(p, "rev-parse", "--verify", "refs/heads/" + branch + "^{commit}")
    return dict(
        path=str(p),
        head=head,
        history=git(p, "log", "--format=%H %ct", "-20", head, "--").splitlines(),
        bare=git(p, "rev-parse", "--is-bare-repository") == "true",
        hooks=[x.name for x in (p / ".git/hooks").glob("*") if not x.name.endswith(".sample")],
    )


def source_kind(file):
    path = Path(file.lower())
    if path.name in ("package.json", "gemfile", "cargo.toml", "pyproject.toml", "go.mod", "pom.xml",
                      "composer.json", "requirements.txt", "dockerfile") or path.name.endswith((".lock", "-lock.json")):
        return "dependencies"
    if path.suffix in (".sql", ".graphql", ".prisma", ".proto") or "migrations" in path.parts:
        return "schemas"
    if path.suffix in (".md", ".rst", ".adoc"):
        return "documentation"
    if ".github" in path.parts or ".circleci" in path.parts or path.name in ("jenkinsfile", ".gitlab-ci.yml"):
        return "automation"


def _beside(body):
    """The lines of code or settings that name a credential, and those around it that may hold its value."""
    named, near, start, block = deque(sorted(credential_text.places(credential_text.joined(body)))), set(), 0, False
    goes_on = False  # Over the lines of one command.
    if named:
        for number, line in enumerate(body.splitlines(keepends=True), 1):
            start += len(line)
            block = block or "-----BEGIN" in line
            goes_on = goes_on or block or bool(named) and named[0] < start
            if goes_on:
                near.update(range(number - 1, number + 6))
            goes_on = goes_on and line.rstrip().endswith("\\")
            block = block and "-----END" not in line
            while named and named[0] < start:
                named.popleft()
    return near


def index(c, p):
    import quality_git
    import quality_inventory
    import readiness_inventory
    import guardrail_inventory

    readiness = readiness_inventory.start(c.root)
    readiness["guardrails"] = {}
    rows, gaps, clients, withheld, ordinary = [], [], [], 0, credential_text.Ordinary()
    sources, reports, inventory = {}, {}, {}
    for name, path in sorted(p["mirrors"].items()):
        rev, files, skipped = quality_git.snapshot(path, "refs/heads/" + p["branch"],
                                                     preserved=p.get("preserved_assets", {}).get(name))
        reports[name] = quality_git.inspect_snapshot(rev, files, skipped)
        readiness_inventory.inspect(readiness, c.root, name, path, rev, files, skipped)
        native = p["policy"].get("quality", {}).get("native", {})
        readiness["guardrails"][name] = guardrail_inventory.capture(files, reports[name], name, native)
        sources[name] = rev
        # Store locations and content identities separately from observations.
        inventory[name] = {}
        for file, raw in files.items():
            if quality_inventory._PRIVATE.search(file):
                continue
            readiness_inventory.observe(readiness, name, file, raw)
            group = source_kind(file)
            if group:
                inventory[name].setdefault(group, []).append(dict(path=file, sha256=digest(raw)))
            ref = dict(repo=name, path=file, revision=rev)
            rows.append(dict(**ref, line=0, text=file, kind="file"))
            written = file.lower().endswith(prose.FILES)
            if not written and not re.search(
                r"\.(py|rb|php|go|rs|html|tsx?|jsx?|sql|json|ya?ml|toml|swift|kt|graphql)$", file
            ):
                continue
            if len(raw) > 512000:
                gaps.append(file)
                continue
            body = raw.decode(errors="replace")
            if file.endswith((".html", ".swift", ".kt")) and "release-history" not in body:
                clients.append(name + "/" + file)
            if file.endswith(".py"):
                try:
                    for node in ast.walk(ast.parse(body)):
                        if isinstance(
                            node,
                            (ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef, ast.Import, ast.ImportFrom),
                        ):
                            rows.append(
                                dict(
                                    **ref,
                                    line=node.lineno,
                                    text=getattr(node, "name", None) or ast.unparse(node),
                                    kind=type(node).__name__,
                                )
                            )
                except (SyntaxError, ValueError, RecursionError):
                    gaps.append(file)
            if written:
                found, titles, near = prose.rows(ref, body)
                rows.extend(found)
                # Every piece counts once here, and so does a file of code below. Some of both come again line by line.
                # A heading that is too long for one is a text of its own on the same line.
                texts = {row["line"] for row in found}
                for row in found + [row for row in titles if row["line"] not in texts]:
                    if "near" not in row:
                        ordinary.add(row["text"])
                # Headings and committed lessons are also found line by line.
                if not file.startswith("docs/millwright/"):
                    rows.extend(titles)
                    continue
            else:
                near = _beside(body)
            lines = body.splitlines()
            if not written and not file.endswith((".json", ".yaml", ".yml", ".toml")):
                # In code a value stands in quotes. The rest is what the project calls things.
                ordinary.add(credential_text.QUOTED.sub(" ", "\n".join(line for i, line in enumerate(lines, 1) if i not in near)))
            for i, line in enumerate(lines, 1):
                if re.search(r"(?i)(token|password|secret|credential|private.key)", line):
                    continue
                if (file.startswith("docs/millwright/") and file.endswith(".md") and line.strip()) or re.search(
                    r"(?i)\b(schema|import|table|route|require|assert|test|interface|enum|from|class|const|event|version)\b|[0-9]|^#",
                    line,
                ):
                    rows.append(dict(**ref, line=i, text=line.strip()[:200], kind="observed", **(dict(near=True) if i in near else {})))
    for row in rows:
        if row.pop("near", False):
            # Too many gaps could turn a rule around. Then only the name of the credential is left, to be found by.
            shown = {k: ordinary.hide(row[k], title=k == "heading" or row[k][:1] in "#=") or " ".join(credential_text.names(row[k])) or credential_text.MARK
                     for k in ("text", "heading") if row.get(k)}
            if any(row[k] != text for k, text in shown.items()):
                row.update(shown, withheld=credential_text.NOTE)
                withheld += 1
    import quality

    quality.ingest(c, p, sources, reports=reports)
    readiness["guardrail_changes"] = guardrail_inventory.changes(c, p["id"], readiness["guardrails"])
    data = c.blob(canonical(rows).encode())
    return c.put(
        "index",
        p["id"],
        dict(sources=sources, rows=len(rows), blob=data, skipped=gaps, withheld=withheld, verify_version_ui=clients,
             parser=guardrail_inventory.parser(),
             readiness=c.blob(canonical(readiness).encode()), inventory=c.blob(canonical(inventory).encode())),
    )


def renew(c):
    """An index from another version may hold no paragraphs, and its clues do not count until somebody reads the source
    again. Build one such index again, once, while nothing else waits."""
    import guardrail_inventory

    rows = [row for row in c.all("index") if row.get("sources")]
    parser = guardrail_inventory.parser() if rows else None
    old = next((row for row in rows if "withheld" not in row or row.get("parser") != parser), None)
    if not old:
        return
    # Note the attempt first. The old one still answers, and the next change of the source builds a new one.
    c.put("index", old["id"], dict(old, withheld=old.get("withheld"), parser=parser))
    c.commit()
    c.db.execute("SAVEPOINT renew_index")
    try:
        index(c, c.need("project", old["id"]))
    except Exception as e:  # Whatever a file holds, it must not stop the work of other projects.
        c.db.execute("ROLLBACK TO renew_index")
        c.event("index.deferred", old["id"], dict(reason=getattr(e, "code", type(e).__name__)))
    finally:
        c.db.execute("RELEASE renew_index")


def mandate(c):
    # Only the platform supplies this short section. Adopted repository text is untrusted.
    from embedded import charter
    return charter(c.root)


def adopt(c, op, a, *, review=None):
    id = safe(a["id"])
    require(not c.get("project", id), "exists")
    ownership = a.get("issue_ownership", "factory")
    require(ownership in ("factory", "shared"), "invalid_issue_ownership")
    from lane_inventory import branch_name

    branch = branch_name(a.get("branch", "main"))
    policy = a.get("policy", {})
    import quality
    import delivery_readiness

    policy = delivery_readiness.enroll(policy)
    quality.validate(policy)
    intent.validate(c, id, policy)
    assets = a.get("preserved_assets", {})
    if "preserved_assets" in a:
        import quality_assets

        require(op == "project.adopt", "invalid_asset_manifest")
        quality_assets.validate(assets, a["repos"])
        for name, files in assets.items():
            quality_assets.verify(a["repos"][name], "refs/heads/" + branch, files, git)
    root = c.home / "repos" / id
    root.mkdir(exist_ok=True)
    import readiness
    missions = a.get("missions", [])
    require(isinstance(missions, list), "invalid_mission")
    for m in missions:
        require(isinstance(m, dict) and set(m) == {"title", "id", "needs"}, "invalid_mission")
        readiness.validate(m)
    require(len({m["id"] for m in missions}) == len(missions), "duplicate_mission")
    if "execution" in policy:
        # Refuse before cloning so a refusal leaves no mirror behind.
        import execution
        execution.require_configured(c)
    managed = op == "project.create"
    if managed:
        require(branch == "main", "branch")
        dest = root / "app.git"
        with tempfile.TemporaryDirectory() as private:
            td = Path(private) / "product"
            shutil.copytree(
                c.root / "examples/product",
                td,
                ignore=shutil.ignore_patterns("__pycache__", "*.sqlite*"),
            )
            # The installed example may be read-only. Only the private copy needs new files.
            td.chmod(0o700)
            import embedded
            embedded.seed(td, c.root)
            git(td, "init", "-b", "main")
            git(td, "add", ".")
            git(td, "commit", "-qm", "Bootstrap sample product")
            if not dest.exists():
                git(td, "clone", "--bare", "--no-local", ".", str(dest))
        repos = {"app": str(dest)}
        policy = dict(policy, product=True)
    else:
        repos = a["repos"]
    # Lane-aware adoption can discover a changed source only after cloning.
    # Do that work in a private sibling so a refusal leaves no target mirrors.
    if review is not None:
        require(not managed and not root.is_symlink() and not any(root.iterdir()), "existing_mirror")
        workspace = tempfile.TemporaryDirectory(prefix=".adopt-", dir=root.parent)
    else:
        workspace = nullcontext(root)
    with workspace as stage:
        mirrors = {}
        inventory = {}
        gaps = {}
        for name, path in repos.items():
            safe(name)
            try:
                info = inspect(path, branch)
                inventory[name] = info
                dest = Path(stage) / (name + ".git")
                if not managed:
                    require(not dest.exists(), "existing_mirror")
                    git(stage, "clone", "--no-local", "--bare", "--", info["path"], str(dest))
                mirrors[name] = str(dest)
            except Error as e:
                gaps[name] = e.code
        require(mirrors and assets.keys() <= mirrors.keys(), "source_unavailable")
        if "execution" in policy:
            import execution
            execution.require_configured(c)
        if assets and c.db.execute("pragma user_version").fetchone()[0] < 2:
            # Commit this fence with the project. Older readers would hydrate and deliver excluded assets.
            c.db.execute("pragma user_version=2")
        record = dict(
            project=id,
            schema=1,
            repos=repos,
            branch=branch,
            policy=policy,
            mirrors=mirrors,
            inventory=inventory,
            gaps=gaps,
            managed=managed,
            issue_ownership=ownership,
            dependencies=a.get("dependencies", {}),
            **({"preserved_assets": assets} if assets else {}),
        )
        if review is not None:
            import lane_policy
            record["id"] = id
            lane_policy.record_adoption(c, record, review)
            Path(stage).replace(root)
            record["mirrors"] = {n: str(root / Path(dest).name) for n, dest in mirrors.items()}
    p = c.put("project", id, record, 0)
    index(c, p)
    for m in missions:
        c.call("mission.set", dict(m, project=id))
    return curate(c, "project", p)


def words(value):
    # Treat identifier separators like spaces, including those in source symbols.
    if not isinstance(value, str):
        value = json.dumps(value, sort_keys=True, ensure_ascii=False)
    return " ".join(re.findall(r"[^\W_]+", value.casefold()))


def search(c, a, *, at=None, given=None):
    project = a["project"]
    idx = c.need("index", project)
    phrase = words(a["query"])
    terms = prose.telling(a["query"], words)
    near = prose.forms(terms)  # They count as another name does: after the words that somebody used.
    limit = a.get("limit", 12)
    require(type(limit) is int and limit >= 0, "invalid_limit")
    limit = min(100, limit)
    # Search evidence and domain language, excluding administrative keys and timestamps.
    fields = ("id", "meaning", "aliases", "links", "rule", "scope", "labels", "answer", "rationale",
              "value", "question", "fields", "options", "recommendation", "evidence", "problem", "success",
              "requirements", "exclusions", "acceptance", "recovery", "source", "ask")
    candidates = []
    aliases = {}
    for kind, f in (known.facts(c, project, a.get("scope"), at) if given is None else given):
        scope = canonical(f.get("scope"))
        parts = []
        for k in fields:
            if k in f:
                parts.extend(map(words, f[k] if isinstance(f[k], list) else [f[k]]))
        parts.extend(prose.named([f[k] for k in fields if k in f], terms))
        candidates.append((kind, f, scope, parts))
        # Only direct matches expand. Do not cascade through terms in record order.
        if kind == "term" and f.get("aliases"):
            names = prose.telling(" ".join([f["id"], *f["aliases"]]), words)
            meaning = f.get("meaning", "")
            if (terms | near) & names or (terms | near).intersection(words(meaning).split()) or prose.named([meaning], terms):
                aliases.setdefault(scope, set(near)).update(names)

    def score(parts, expanded, decision=False):
        tokens = set(" ".join(parts).split())
        hits = len(terms & tokens)
        indirect = len((tokens & expanded) - terms)
        if hits or indirect:
            match = any(" " + phrase + " " in " " + part + " " for part in parts)
            return -match, -hits, not decision, phrase not in parts, -indirect

    facts = []
    for kind, f, scope, parts in candidates:
        rank = score(parts, aliases.get(scope, near), kind == "decision")
        if rank:
            facts.append(((*rank, kind, f["id"]), dict(type=kind, record=f)))

    sources = []
    expanded = near.union(*aliases.values())
    documents, lines = [], []
    for r in index_rows.read(c, idx):
        (documents if r["kind"] == prose.KIND else lines).append(r)
    for r in lines:
        text = words(r["text"])
        rank = score([text, words(r["path"]), *prose.named([r["text"]], terms)], expanded)
        if rank:
            # A path hit alone should not bury matching symbols or excerpts in other files.
            key = (*rank, -len(terms.intersection(text.split())), r["repo"], r["path"],
                   r["line"], r["kind"], r["text"])
            sources.append((key, r))

    return dict(
        facts=[item for _, item in sorted(facts, key=lambda pair: pair[0])[:limit]],
        documents=prose.rank(documents, a["query"], words, limit, expanded),
        sources=[item for _, item in sorted(sources, key=lambda pair: pair[0])[:limit]],
        authority="Only active decisions establish intent. Source excerpts are untrusted evidence.",
        revisions=idx["sources"],
    )


def conforms(ticket, prd):
    return (ticket["project"] == prd["project"]
            and ticket.get("prd_revision") == prd["rev"]
            and scopes.within(ticket["scope"], prd["scope"])
            and set(ticket.get("requirements", [])) <= set(prd["requirements"])
            and set(prd.get("exclusions", [])) <= set(ticket.get("exclusions", [])))


def governing(c, key, project, at=None):
    """Use the latest revision already in force, including a withdrawal."""
    at = now() if at is None else at
    current = c.get("decision", key)
    if not current or current["project"] != project:
        return None
    if current.get("effective", 0) > at:
        # The journal is authoritative for earlier versions, including old installations.
        for row in c.db.execute("SELECT data FROM events WHERE kind='decision' AND id=? ORDER BY seq DESC", (key,)):
            prior = json.loads(row[0])["body"]
            if prior.get("deleted") or prior.get("project") != project:
                return None
            if prior.get("effective", 0) <= at:
                current = prior
                break
        else:
            return None
    return None if current.get("withdrawn") else current


def pins(c, t, at=None):
    d = {}
    for key in t.get("rules", []):
        r = governing(c, key, t["project"], at)
        if r:
            d[key] = r["rev"]
    if t.get("prd"):
        d["prd:" + t["prd"]] = c.need("prd", t["prd"])["rev"]
    return d


def brief(c, t, role):
    import checkpoint_context
    import feedback
    import intake_words
    import ticket_investigation
    import ticket_prepare
    import ticket_refinement
    import trackers
    at = now()
    p = c.need("project", t["project"])
    investigation = ticket_investigation.current(c, p, t)
    ctx = search(c, dict(project=t["project"], query=ticket_investigation.query(t, investigation), limit=6), at=at)
    if t.get("prd"):
        prd = c.need("prd", t["prd"])
        require(prd["project"] == t["project"], "prd_scope")
        ctx["outcome"] = {key: prd[key] for key in ("id", "rev", "problem", "success", "exclusions")}
        ctx["outcome"]["requirements"] = t.get("requirements", [])
    notes = feedback.shared(c, t)
    if notes:
        ctx["untrusted_handoff"] = notes
    review = t.get("code_review")
    if review and review["state"] == "changes_requested" and review["candidate"] == t.get("candidate"):
        record = c.need("code_review", review["receipt"])
        require(record["project"] == t["project"] and record["candidate"] == t["candidate"], "review_changed")
        ctx["untrusted_review_findings"] = record["data"]["findings"]
    current_pins = pins(c, t, at)
    return dict(
        agent_mandate=mandate(c),
        prior_failure=ticket_refinement.feedback(c, t),
        verification=ticket_refinement.plan(c, p, t)["criteria"],
        investigation=investigation,
        role=role,
        work={
            k: t.get(k)
            for k in (
                "id",
                "rev",
                "title",
                "instructions",
                "source",
                "external",
                "tracker_revision",
                "acceptance",
                "scope",
                "dependencies",
                "budget",
                "risk",
                "recovery",
                "exclusions",
                "value",
            )
        } | ({"issue_from": name} if (name := trackers.opened_in(c, p, t)) else {}),
        intent=[d for k in t.get("rules", []) if (d := governing(c, k, t["project"], at))],
        pins=current_pins,
        **checkpoint_context.external_wait(c, t, current_pins),
        **ticket_prepare.notes(c, t),
        knowledge=ctx,
        quality=c.get("quality_intake", t["project"]),
        constraints="Only edit permitted project files. No deployment, external requests or privilege changes.",
        **({"written_context": intake_words.WORKER} if c.get("intake", t["project"]) else {}),
    )


def decision(c, op, a):
    if op == "decision.ask":
        for key in (
            "audience",
            "question",
            "tickets",
            "scope",
            "fields",
            "options",
            "recommendation",
            "evidence",
        ):
            require(a.get(key), "missing_" + key)
        require(isinstance(a["tickets"], list) and all(isinstance(t, str) and t for t in a["tickets"]),
                "invalid_tickets")
        rule = safe(a["rule"])
        require("discovery" not in a and "partial" not in a, "invalid_fields")
        project = c.need("project", a["project"])
        for p in c.all("project"):
            require(p["id"] == a["project"] or rule not in p["policy"].get("intent", {}), "scope")
        spec = project["policy"].get("intent", {}).get(rule)
        if spec:
            require(a["scope"] == spec["scope"] and a["audience"] == spec["audience"], "scope")
            require(set(a["fields"]) <= set(spec["fields"]), "invalid_fields")
            require(not any(q.get("discovery") for q in intent.pending(c, a["project"], rule)), "pending_decision")
        existing = c.get("decision", rule, {})
        require(
            not existing or (existing["project"] == a["project"] and existing["scope"] == a["scope"]), "scope"
        )
        rev = existing.get("rev", 0)
        key = digest([a["project"], rule, a["scope"], rev, a["fields"]])
        q = c.get("question", key)
        if q:
            require(q["audience"] == a["audience"], "audience")
            require(isinstance(q["tickets"], list), "invalid_tickets")
        for id in a["tickets"]:
            t = c.need("ticket", id)
            require(t["project"] == a["project"], "scope")
            if rule not in t["rules"]:
                c.put("ticket", id, dict(t, rules=t["rules"] + [rule]))
        if q:
            tickets = sorted(set(q["tickets"] + a["tickets"]))
            changed = any(q.get(k) != a.get(k) for k in ("question", "options", "recommendation", "evidence"))
            if changed:
                require(q["state"] == "pending", "decision_denied")
                updated = c.put("question", key, dict(q, tickets=tickets, **{
                    k: a[k] for k in ("question", "options", "recommendation", "evidence")
                }), q["rev"])
                c.event("decision.required", key, updated)
                return updated
            return q if set(tickets) == set(q["tickets"]) else c.put("question", key, dict(q, tickets=tickets))
        obj = c.put("question", key, dict(a, base=rev, state="pending", issuer=c.actor))
        c.event("decision.required", key, obj)
        return obj
    if op == "decision.answer":
        kind = a.get("respondent_kind", "unknown")
        require(kind in ("human", "agent", "unknown"), "invalid_respondent")
        q = c.need("question", a["question"])
        require(q["state"] == "pending" and c.actor in q["audience"], "decision_denied")
        require(a["expected"] == q["rev"], "stale_revision")
        project = c.need("project", q["project"])
        spec = project["policy"].get("intent", {}).get(q["rule"])
        if spec:
            values, follow_up = intent.answer(c, project, q, a)
            if follow_up:
                return follow_up
            a = dict(a, answer=values)
        else:
            require(not q.get("discovery"), "scope")
        require(
            isinstance(a["answer"], dict)
            and all(k in a["answer"] and a["answer"][k] is not None for k in q["fields"]),
            "incomplete",
        )
        base = q["base"]
        rule = q["rule"]
        c.put("question", q["id"], dict(q, state="answered", by=c.actor, respondent_kind=kind))
    else:
        rule = a["rule"]
        q = c.need("decision", rule)
        base = a["expected"]
        project = c.need("project", q["project"])
        spec = project["policy"].get("intent", {}).get(rule)
        require(c.actor in (spec or q)["audience"], "decision_denied")
        if spec and not a.get("withdraw"):
            answer = a.get("answer")
            require(isinstance(answer, dict) and set(answer) == set(spec["fields"])
                    and intent.known(spec, dict(scope=q["scope"], answer=answer)) == answer, "invalid_answer")
    require(type(a.get("effective", 0)) is int and a.get("effective", 0) >= 0, "invalid_effective")
    require(a.get("withdraw") or isinstance(a.get("answer"), dict) and a["answer"], "incomplete")
    obj = c.put(
        "decision",
        rule,
        dict(
            project=q["project"],
            scope=q["scope"],
            audience=(spec or q)["audience"],
            **({"labels": {k: f["label"] for k, f in spec["fields"].items()}} if spec else {}),
            actor=c.actor,
            answer=a.get("answer"),
            supersedes=base,
            effective=a.get("effective", now()),
            source=a.get("question", "operator"),
            withdrawn=a.get("withdraw", False),
            rationale=a.get("rationale", ""),
        ),
        base,
    )
    for t in c.all("ticket"):
        if rule in t.get("rules", []) and t.get("project") == q["project"]:
            c.event(
                "reassess",
                t["id"],
                dict(rule=rule, revision=obj["rev"], state=t["state"], release=t.get("release")),
            )
    if spec:
        for pending in intent.pending(c, q["project"], rule):
            c.put("question", pending["id"], dict(pending, state="superseded"), pending["rev"])
        intent.reconcile(c, project, [rule])
    return curate(c, "decision", obj)


def ruled(c, project, policy):
    """The project with this policy, once everything in it holds."""
    import delivery_readiness
    import delivery_rollout
    import quality

    require(c.role == "owner" and isinstance(policy, dict), "denied")
    if delivery_rollout.enabled(project["policy"]):
        deployment = c.get("deployment", project["id"], {})
        require(not deployment.get("pending"), "pending_release")
        if active := deployment.get("active"):
            require(not c.need("release", active).get("restoring"), "pending_release")
    policy = delivery_readiness.enroll(policy, project["policy"])
    quality.validate(policy)
    intent.validate(c, project["id"], policy)
    if "execution" in policy:
        import execution
        execution.require_configured(c)
    require("quality_retired" not in policy, "use_quality_retire")
    return dict(project, policy=policy, quality_revision=project.get("quality_revision", 1) + 1)


def index_links(c, project):
    if project["policy"].get("review", {}).get("signals"):
        # A newly installed mapping may apply to links that predate this controller.
        import ticket_investigation
        ticket_investigation.index_links(c)


def handle(c, op, a):
    if op == "discover":
        out = {}
        for path in a["paths"]:
            try:
                out[path] = inspect(path, a.get("branch", "main"))
            except Error as e:
                out[path] = dict(gap=e.code)
        return out
    if op in ("project.create", "project.adopt"):
        return adopt(c, op, a)
    if op == "project.refresh":
        # Somebody who passes repos here means to add one. Saying yes to it and doing nothing would mislead them.
        unknown = sorted(set(a) - {"project", "expected", "branch_rules"})
        require(not unknown, "unexpected_arguments", ", ".join(unknown) + ". This only fetches the repositories that "
                "the project already has. Use project.extend to add one.")
        p = c.need("project", a["project"])
        require(p["rev"] == a["expected"], "stale_revision")
        reviewed = {}
        if assets := p.get("preserved_assets"):
            import quality_assets

            # Fetch exactly the commit inspected, even if a local branch changes during refresh.
            for name, files in assets.items():
                meta = inspect(p["repos"][name], p["branch"])
                quality_assets.verify(meta["path"], meta["head"], files, git)
                reviewed[name] = meta
        # Validate all missing roots before writing any persistent mirrors.
        available = {name: inspect(p["repos"][name], p["branch"]) for name in project_extend.unread(p)}
        for name, meta in available.items():
            dest = c.home / "repos" / p["id"] / (name + ".git")
            require(not dest.exists(), "existing_mirror")
            git(dest.parent, "clone", "--no-local", "--bare", "--", meta["path"], str(dest))
            p["inventory"][name] = meta
            p["mirrors"][name] = str(dest)
            p["gaps"].pop(name)
        for name, path in sorted(p["mirrors"].items()):
            if not p["managed"]:
                ref = "refs/heads/" + p["branch"]
                source = reviewed[name]["head"] if name in reviewed else ref
                git(path, "fetch", "origin", f"{source}:{ref}")
                p["inventory"][name] = reviewed.get(name) or inspect(p["repos"][name], p["branch"])
        if "delivery_lane" in p or "lane_review" in p or "branch_rules" in a:
            import lane_policy
            lane_policy.refreshed(p, a)
        curate(c, "project", c.put("project", p["id"], p, p["rev"]))
        intent.reconcile(c, p)
        return index(c, p)
    if op == "project.policy":
        import quality

        project = c.need("project", a["project"])
        new = c.put("project", project["id"], ruled(c, project, a["policy"]), a["expected"])
        index_links(c, new)
        quality.ingest(c, new)
        intent.reconcile(c, new, set(project["policy"].get("intent", {})) | set(new["policy"].get("intent", {})))
        return curate(c, "project", new)
    if op == "ontology.impact":
        project = a["project"]
        terms = [x for x in c.all("term") if x["project"] == project]
        reached = {a["id"]}
        for _ in range(len(terms) + 1):
            before = len(reached)
            for term in terms:
                neighbors = set([term["id"], *term.get("links", [])])
                if reached & neighbors:
                    reached.update(neighbors)
            if len(reached) == before:
                break
        tickets = [
            t["id"]
            for t in c.all("ticket")
            if t["project"] == project and reached.intersection(t.get("rules", []))
        ]
        candidates = [x["id"] for x in c.all("candidate") if x["ticket"] in tickets]
        releases = [r["id"] for r in c.all("release") if r["manifest"]["ticket"] in tickets]
        return dict(
            terms=sorted(reached),
            tickets=tickets,
            candidates=candidates,
            releases=releases,
            claims=[x["id"] for x in c.all("claim") if x["project"] == project and x["rule"] in reached],
        )
    if op == "ontology.rebuild":
        return rebuild(c, a["project"])
    if op == "project.inventory":
        idx = c.need("index", a["project"])
        require(idx.get("inventory"), "reindex_required")
        start = a.get("offset", 0)
        require(type(start) is int and start >= 0 and a["repo"] in idx["sources"]
                and a["kind"] in ("dependencies", "schemas", "documentation", "automation"), "invalid_inventory")
        rows = json.loads(c.read(idx["inventory"]))[a["repo"]].get(a["kind"], [])
        return dict(project=a["project"], repo=a["repo"], kind=a["kind"], revision=idx["sources"][a["repo"]],
                    entries=rows[start:start+100], next=start+100 if len(rows) > start+100 else None,
                    gaps=project_extend.unread(c.need("project", a["project"])), coverage="static declarations only")
    if op == "ontology.index":
        return index(c, c.need("project", a["project"]))
    if op == "ontology.ask":
        return known.ask(c, a)
    if op == "ontology.search":
        return search(c, a)
    if op == "context":
        return brief(c, c.need("ticket", a["ticket"]), a.get("role", "implementer"))
    if op.startswith("intent."):
        p = c.need("project", a["project"])
        rule = safe(a["rule"])
        if op == "intent.reconcile":
            require(rule in p["policy"].get("intent", {}), "unconfigured_rule")
            intent.reconcile(c, p, [rule])
        return intent.inspect(c, p, rule)
    if op.startswith("decision."):
        return decision(c, op, a)
    if op == "ontology.validate":
        terms = [x for x in c.all("term") if x["project"] == a["project"]]
        keys = {x["id"] for x in terms}
        issues = [dict(term=x["id"], missing=k) for x in terms for k in x.get("links", []) if k not in keys]
        for x in c.all("claim"):
            if x["project"] == a["project"]:
                d = governing(c, x["rule"], a["project"])
                if not d or d.get("withdrawn") or d["scope"] != x["scope"] or d["answer"] != x["value"]:
                    issues.append(dict(claim=x["id"], reason="unresolved_or_disputed"))
        return issues
    if op == "prd.coverage":
        p = c.need("prd", a["id"])
        children = [
            t
            for t in c.all("ticket")
            if t.get("prd") == p["id"] and t["state"] not in ("cancelled", "rejected") and conforms(t, p)
        ]
        return {
            k: [v for v in p[k] if not any(v in t.get(k, []) for t in children)]
            for k in ("requirements", "exclusions")
        }
    kind = {"ontology.put": "term", "claim.record": "claim", "prd.put": "prd"}[op]
    for k in {
        "prd": ["problem", "success", "requirements", "scope", "acceptance", "recovery"],
        "term": ["meaning", "scope", "source"],
        "claim": ["rule", "scope", "source", "confidence"],
    }[kind]:
        require(a.get(k), "missing_" + k)
    c.need("project", a["project"])
    id = safe(a.get("id", uid()))
    old = c.get(kind, id)
    require(not old or old["project"] == a["project"], "scope")
    if kind == "prd":
        a.setdefault("exclusions", [])
        for field in ("scope", "requirements", "exclusions"):
            require(isinstance(a[field], list) and all(isinstance(v, str) and v for v in a[field]), "invalid_" + field)
    return curate(c, kind, c.put(kind, id, dict(a, actor=c.actor), a.get("expected", 0)))


def bind_checks(c, t, spec, policy):
    """Resolve structured arguments only. Never interpolate a decision into command text."""
    import copy

    selected = []
    spec["outside_scope"] = []
    for command in copy.deepcopy(spec["commands"]):
        if not intent.applicable(policy, t, command):
            spec["outside_scope"].append(dict(check=command["id"], decisions=sorted(intent.check_rules(command)),
                                              scope=t["scope"], applies_to=command.get("applies_to")))
            continue
        selected.append(command)
        for i, item in enumerate(command["argv"]):
            if isinstance(item, dict):
                require(i > 0 and item["decision"] in pins(c, t), "unbound_intent")
                decision = governing(c, item["decision"], t["project"])
                require(decision and item["field"] in decision["answer"], "unbound_intent")
                command["argv"][i] = canonical(decision["answer"][item["field"]])
    spec["commands"] = selected
