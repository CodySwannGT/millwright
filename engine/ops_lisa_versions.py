"""Static evidence for Lisa. Installation and successful application are distinct observations."""

import json
import re
from datetime import datetime
from pathlib import Path

from core import digest

NAMES = ("@codyswann/lisa", "lisa")
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?")
REQUEST = re.compile(r"[0-9A-Za-z.~^+*<>=| -]{1,100}")
STRING = r'"(?:[^"\\]|\\.)*"'


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def document(data, bun=False):
    if len(data) > 16 * 1024**2:
        raise ValueError("oversize input")
    text = data.decode("utf-8-sig")
    if bun:
        # Bun text locks use JSONC. Leave comment delimiters and commas in strings untouched.
        for skip in (r"//[^\r\n]*|/\*.*?\*/", r",(?=\s*[}\]])"):
            text = re.sub(STRING + "|" + skip, lambda m: m[0] if m[0][0] == '"' else " ", text, flags=re.S)
    obj = json.loads(text, object_pairs_hook=unique)
    if not isinstance(obj, dict):
        raise ValueError("expected object")
    return obj


def receipt_info(data):
    row = document(data)
    if any(k in row for k in ("schema_version", "lisa_version", "apply_mode")):
        if type(row.get("schema_version")) is not int or row["schema_version"] != 1:
            raise ValueError("unsupported receipt")
        version = row.get("lisa_version")
        applied = datetime.fromisoformat(row.get("applied_at", ""))
        mode = row.get("apply_mode", "unknown")
        stale = row.get("stale_paths")
        if mode not in ("full", "postinstall-safe", "unknown") or (stale is not None and not isinstance(stale, list)):
            raise ValueError("invalid receipt")
        info = dict(mode=mode, applied_at=applied.isoformat(), stale_paths=len(stale) if stale is not None else None)
    else:
        # Compatibility with the original operator exports and offline fixtures.
        version = row.get("lisaVersion", row.get("version"))
        info = dict(mode="unknown")
    if not isinstance(version, str) or not VERSION.fullmatch(version) or len(version) > 100:
        raise ValueError("invalid receipt version")
    if any(row.get(k, version) != version for k in ("version", "lisaVersion")):
        raise ValueError("ambiguous receipt")
    return dict(info, version=version)


def receipts(snapshot, sources, unknown):
    data = {k: snapshot[k] for k in snapshot
            if k.startswith(".lisa/") and "receipt" in k and k.endswith(".json")}
    if "receipt" in sources:
        data["machine"] = Path(sources["receipt"]).read_bytes()
    reports = {}
    for path, raw in data.items():
        try:
            info = receipt_info(raw)
        except (ValueError, TypeError, RecursionError):
            unknown.append("unreadable receipt:" + path)
            continue
        reports[path] = info
        if info["mode"] == "postinstall-safe" or info.get("stale_paths"):
            unknown.append("partial apply:" + path)
    versions = {k: v["version"] for k, v in reports.items()}
    if len(set(versions.values())) > 1:
        unknown.append("conflicting receipts")
    return dict(receipts=versions, apply_receipts=reports,
                receipt=only(versions.values()) if len(versions) == len(data) else None)


def only(values):
    choices = set(values)
    return next(iter(choices)) if len(choices) == 1 else None


def installation(root, snapshot, sources, unknown):
    result = receipts(snapshot, sources, unknown)
    installed_files = {}
    gaps = []

    def obj(path):
        raw = snapshot.get(path)
        if path.startswith("node_modules/"):
            source = root / path
            if source.resolve() != source:
                unknown.append("linked version source:" + path)
                return {}
            if source.is_file() and source.stat().st_size <= 1024**2:
                raw = source.read_bytes()
                installed_files[path] = digest(raw)
            elif source.exists():
                unknown.append("unresolved version source:" + path)
        if raw is not None:
            try:
                return document(raw, path == "bun.lock")
            except (ValueError, RecursionError):
                unknown.append("unresolved version source:" + path)
        return {}

    manifest, npm, bun = map(obj, ("package.json", "package-lock.json", "bun.lock"))
    scripts = manifest.get("scripts", {})
    if not isinstance(scripts, dict):
        unknown.append("unresolved scripts:package.json")
        scripts = {}
    result["lisa_scripts"] = sorted(k for k, v in scripts.items()
                                    if isinstance(v, str) and re.search(r"(?i)\blisa\b", v))
    packages = {}
    for name in NAMES:
        declarations, locks = {}, {}
        path = f"node_modules/{name}"
        source = path + "/package.json"
        current = obj(source)
        for section in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
            deps = manifest.get(section, {})
            if not isinstance(deps, dict) or (name in deps and
                    not (isinstance(deps[name], str) and REQUEST.fullmatch(deps[name]))):
                unknown.append("unresolved version source:package.json")
            elif name in deps:
                declarations[section] = deps[name]

        def resolved(version, origin):
            if isinstance(version, str) and len(version) <= 100 and VERSION.fullmatch(version):
                return version
            unknown.append("unresolved version source:" + origin)
            return None

        installed = None
        if source in installed_files:
            if current.get("name", name) != name:
                unknown.append("package identity mismatch:" + source)
            else:
                installed = resolved(current.get("version"), source)
        for lock, table, key in (("package-lock.json", npm, path), ("bun.lock", bun, name)):
            entries = table.get("packages", {})
            if lock == "package-lock.json" and "packages" not in table:
                entries, key = table.get("dependencies", {}), name
            if not isinstance(entries, dict):
                unknown.append("unresolved version source:" + lock)
                continue
            if key not in entries:
                continue
            item = entries[key]
            value = None
            if lock == "bun.lock":
                if isinstance(item, list) and item and isinstance(item[0], str) and item[0].startswith(name + "@"):
                    value = item[0][len(name) + 1:]
            elif isinstance(item, dict) and item.get("name", name) == name:
                value = item.get("version")
            locks[lock] = resolved(value, lock)
        if not (declarations or locks or installed):
            continue
        declared, pinned = only(declarations.values()), only(locks.values())
        if declarations and not declared:
            unknown.append("conflicting declarations:" + name)
        if len(locks) > 1 and not pinned:
            unknown.append("conflicting locks:" + name)
        if installed and pinned and installed != pinned:
            gaps.append("installed differs from lock:" + name)
        if installed and result["receipt"] and installed != result["receipt"]:
            gaps.append("applied differs from installed:" + name)
        if declared and pinned and VERSION.fullmatch(declared) and declared != pinned:
            gaps.append("declaration differs from lock:" + name)
        packages[name] = dict(declarations=declarations, locks=locks, declared=declared, pinned=pinned,
                              installed=installed)
    if len(packages) > 1:
        unknown.append("multiple Lisa packages")
    for path in ("bun.lockb", "yarn.lock", "pnpm-lock.yaml"):
        if path in snapshot:
            unknown.append("unresolved version source:" + path)
    single = next(iter(packages.values())) if len(packages) == 1 else {}
    return dict(result, packages=packages, version_gaps=gaps, installed_files=installed_files,
                **{k: single.get(k) for k in ("declared", "pinned", "installed")})
