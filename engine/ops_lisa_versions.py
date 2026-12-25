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
    if GATE_CONFIG in snapshot:
        gates = gate_inventory(snapshot[GATE_CONFIG], scripts)
        if gates is not None:
            result["gates"] = gates
            unknown.append(GATE_HOLD)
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


GATE_CONFIG = ".lisa.config.json"
GATE_HOLD = "unverified Lisa gates"
LEVELS = ("required", "optional", "off")


def _fingerprint(text):
    if not isinstance(text, str) or not text.strip():
        raise ValueError("missing text")
    return digest(text.encode())


def _declaration(gate, moment, value, scripts):
    """Describe literal references. Registry defaults and actual job bindings are separate evidence."""
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,99}", gate) or not re.fullmatch(
        r"[a-z][a-z0-9-]{0,49}(?::[a-zA-Z0-9_.-]{1,64})?", moment
    ):
        raise ValueError("unsupported identifier")
    fields = {"level": value} if isinstance(value, str) else value
    if not isinstance(fields, dict) or fields.get("level") not in LEVELS:
        raise ValueError("unknown level")
    row = dict(gate=gate, moment=moment, level=fields["level"], sha256=digest(value))
    unresolved = bool(fields.keys() - {"level", "run", "await", "posted_by"})
    if "run" in fields:
        row["run_sha256"] = _fingerprint(fields["run"])
        command = scripts.get(fields["run"])
        if isinstance(command, str) and command.strip():
            row["script_sha256"] = _fingerprint(command)
        else:
            unresolved = True
    if "await" in fields or "posted_by" in fields:
        issuer = fields.get("posted_by")
        if "await" in fields:
            row["await_sha256"] = _fingerprint(fields["await"])
        if type(issuer) is int and issuer > 0:
            row["posted_by"] = issuer
        if "run" in fields or "await_sha256" not in row or "posted_by" not in row:
            unresolved = True
    return dict(row, unresolved=unresolved)


def gate_inventory(raw, scripts):
    """Index declared behavior only. A partial parse must never establish parity."""
    result = dict(sha256=digest(raw), declarations=[], unresolved=0)
    try:
        config = document(raw)
        if "gates" not in config:
            return None
        gates = config["gates"]
        if not isinstance(gates, dict):
            raise ValueError("unknown gate shape")
        if "runner" in gates:
            result["runner_sha256"] = _fingerprint(gates["runner"])
        for gate, moments in sorted(gates.items()):
            if gate == "runner":
                continue
            if not isinstance(moments, dict) or not moments:
                result["unresolved"] += 1
                continue
            for moment, value in sorted(moments.items()):
                if len(result["declarations"]) >= 1024:
                    result["truncated"] = True
                    raise ValueError("oversize inventory")
                try:
                    row = _declaration(gate, moment, value, scripts)
                except (ValueError, RecursionError):
                    result["unresolved"] += 1
                    continue
                result["declarations"].append(row)
                result["unresolved"] += int(row["unresolved"])
    except (ValueError, RecursionError):
        result["unresolved"] += 1
    return result
