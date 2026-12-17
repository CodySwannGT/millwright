"""Offline leads from explicit package declarations in selected snapshots. No dependency resolution."""

from collections import defaultdict
from itertools import islice
import json
import posixpath
import re
import tomllib

import quality_inventory

FILES = {"package.json": "npm", "Cargo.toml": "cargo", "pyproject.toml": "python", "go.mod": "go"}
NAMES = {
    "npm": r"(?:@[a-z0-9_.-]+/)?[a-z0-9][a-z0-9_.-]*",
    "cargo": r"[A-Za-z0-9_-]+",
    "python": r"[A-Za-z0-9][A-Za-z0-9_.-]*",
    "go": r"[A-Za-z0-9_.~-]+(?:/[A-Za-z0-9_.~-]+)*",
}


def _name(kind, name):
    if isinstance(name, str) and len(name) <= 256 and re.fullmatch(NAMES[kind], name):
        return re.sub("[-_.]+", "-", name.lower()) if kind == "python" else name


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError
    return result


def _go(text):
    module, block, needs, replaced = None, "", [], set()
    for line in text.splitlines():
        words = line.partition("//")[0].split()
        if not words:
            continue
        if words == [")"]:
            block = ""
        elif len(words) == 2 and words[1] == "(":
            block = words[0]
        else:
            section = block or words.pop(0)
            if section == "module" and len(words) == 1:
                if module is not None:
                    raise ValueError
                module = words[0]
            if section == "require" and len(words) == 2 and words[1].startswith("v"):
                needs.append(words[0])
            if section == "replace" and words:
                replaced.add(words[0])
    if not module or block:
        raise ValueError
    return module, [(k, "require", False) for k in needs if k not in replaced], None


def _parse(kind, raw):
    text = raw.decode("utf-8-sig")
    if kind == "go":
        return _go(text)
    needs = []
    if kind == "npm":
        data = json.loads(text, object_pairs_hook=_unique)
        name = data.get("name")
        members = data.get("workspaces")
        if isinstance(members, dict):
            members = members.get("packages")
        for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            for key, value in data.get(section, {}).items():
                if not isinstance(value, str):
                    continue
                if value.startswith("npm:"):
                    alias = re.fullmatch(r"npm:((?:@[^/]+/)?[^@]+)(?:@[^:/]+)?", value)
                    if alias:
                        needs.append((alias[1], section, False))
                elif value.startswith("workspace:"):
                    needs.append((key, section, True))
                elif value and not any(c in value for c in ":/#"):
                    needs.append((key, section, False))
    elif kind == "cargo":
        data = tomllib.loads(text)
        name = data.get("package", {}).get("name")
        workspace = data.get("workspace", {})
        members = workspace.get("members")
        for section in ("dependencies", "build-dependencies", "dev-dependencies", "workspace.dependencies"):
            declarations = workspace if section == "workspace.dependencies" else data
            for key, value in declarations.get(section.split(".")[-1], {}).items():
                spec = value if isinstance(value, dict) else {}
                if isinstance(value, (dict, str)) and "git" not in spec and not spec.get("workspace"):
                    needs.append((spec.get("package", key), section, spec.get("path", False)))
    else:
        data = tomllib.loads(text)
        project, tools = data.get("project", {}), data.get("tool", {})
        name = project.get("name")
        members = tools.get("uv", {}).get("workspace", {}).get("members")
        groups = [("project.dependencies", project.get("dependencies", []))]
        groups.extend(("project.optional-dependencies", v)
                      for v in project.get("optional-dependencies", {}).values())
        for section, items in groups:
            if not isinstance(items, list):
                raise ValueError
            for item in items:
                match = re.match(r"([A-Za-z0-9_.-]+)\s*(?:\[[^\]]*\]\s*)?(?=$|[;(<>=!~])", item)
                if match:
                    needs.append((match[1], section, False))
    if members is not None and not (isinstance(members, list) and all(isinstance(x, str) for x in members)):
        raise ValueError
    return name, needs, members


def relationships(sources):
    """Consumer -> unique provider. Keep package identifiers and version expressions in memory only."""
    reports, providers, pending = {}, defaultdict(list), []
    coverage = dict(paths=0, manifests=0, bytes=0, skipped=0, invalid=0, ambiguous=0,
                    truncated=len(sources) > 64)
    for repo in sorted(islice(sources, 64)):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", repo):
            coverage["skipped"] += 1
            continue
        report = reports[repo] = dict(manifests=0, packages=0, locations=[], workspaces=[], internal=[])
        for path, raw in sources[repo].items():
            if coverage["paths"] >= 200000:
                coverage["truncated"] = True
                break
            coverage["paths"] += 1
            kind = FILES.get(path.rsplit("/", 1)[-1])
            if not kind:
                continue
            if (len(path) > 220 or not re.fullmatch(r"[a-zA-Z0-9._@+ /-]+", path)
                    or quality_inventory._PRIVATE.search(path) or re.search("(?i)token|password|secret|credential", path)
                    or set(path.split("/")) & {"", "..", ".", "node_modules", "vendor", ".venv", "fixtures"}):
                coverage["skipped"] += 1
                continue
            if (len(raw) > 256 * 1024 or coverage["manifests"] >= 512
                    or coverage["bytes"] + len(raw) > 4 * 1024**2):
                coverage["truncated"] = True
                continue
            coverage["manifests"] += 1
            coverage["bytes"] += len(raw)
            try:
                name, needs, members = _parse(kind, raw)
            except (ValueError, AttributeError, TypeError, RecursionError, OverflowError):
                coverage["invalid"] += 1
                continue
            report["manifests"] += 1
            if members is not None:
                if len(report["workspaces"]) < 8:
                    report["workspaces"].append(dict(kind=kind, path=path, patterns=len(members)))
                else:
                    coverage["truncated"] = True
            if package := _name(kind, name):
                report["packages"] += 1
                providers[kind, package].append((repo, path))
                if len(report["locations"]) < 16:
                    report["locations"].append(dict(kind=kind, path=path))
                else:
                    coverage["truncated"] = True
            for key, section, local in needs:
                if len(pending) >= 32768:
                    coverage["truncated"] = True
                    break
                if isinstance(local, str):
                    expected = posixpath.normpath(posixpath.join(posixpath.dirname(path), local, "Cargo.toml"))
                else:
                    expected = "*" if local else ""
                if package := _name(kind, key):
                    pending.append((repo, path, kind, package, section, expected))

    pairs = {}
    for source, path, kind, package, section, local in sorted(pending):
        candidates = providers.get((kind, package), ())
        if len(candidates) != 1:
            coverage["ambiguous"] += int(len(candidates) > 1)
            continue
        target, manifest = candidates[0]
        if source == target:
            if path == manifest or local not in ("", "*", manifest):
                continue
            rows, limit = reports[source]["internal"], 16
        elif local:
            continue
        elif (source, target) not in pairs and len(pairs) >= 128:
            coverage["truncated"] = True
            continue
        else:
            rows, limit = pairs.setdefault((source, target), []), 3
        row = dict(kind=kind, source=path, target=manifest, section=section)
        if len(rows) < limit:
            if row not in rows:
                rows.append(row)
        else:
            coverage["truncated"] = True
    edges = [{"from": a, "to": b, "evidence": rows} for (a, b), rows in pairs.items()]
    return dict(advisory=True, edges=edges, repositories=reports, coverage=coverage)
