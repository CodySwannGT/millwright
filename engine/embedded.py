"""Local checkout integration. Never register these writes as controller operations."""

import json
import os
from pathlib import Path
import stat
import sys
import tempfile

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import Error, canonical, digest, require

ROOT = Path(__file__).resolve().parents[1]
SKILLS = (".agents/skills/millwright/SKILL.md", ".claude/skills/millwright/SKILL.md")
CLAUDE = ("CLAUDE.md", ".claude/CLAUDE.md")
GUIDES = ("AGENTS.md", "AGENTS.override.md", *CLAUDE)
RECEIPT = ".agents/millwright.json"
PATHS = (*GUIDES, *SKILLS, RECEIPT)
START = "<!-- millwright:begin -->"
END = "<!-- millwright:end -->"


def charter(root):
    text, separator, _ = (root / "AGENTS.md").read_text().partition("\n## ")
    require(separator and text.strip(), "missing_agent_mandate")
    return text.strip()


def owned(files):
    raw = files.get(RECEIPT)
    if raw is None:
        return {}
    def unique(pairs):
        obj = dict(pairs)
        require(len(obj) == len(pairs), "invalid_receipt")
        return obj

    receipt = json.loads(raw, object_pairs_hook=unique)
    require(isinstance(receipt, dict) and set(receipt) == {"schema", "managed"} and type(receipt["schema"]) is int
            and receipt["schema"] == 1
            and isinstance(receipt.get("managed"), dict), "invalid_receipt")
    managed = receipt["managed"]
    # Nothing from a checkout may select new destinations.
    require(set(managed) <= set(PATHS[:-1]) and all(
        isinstance(v, dict) and set(v) == {"mode", "sha256"}
        and (v["mode"] == "file" or (v["mode"] == "block" and path in GUIDES))
        and isinstance(v["sha256"], str) and len(v["sha256"]) == 64
        and all(c in "0123456789abcdef" for c in v["sha256"])
        for path, v in managed.items()), "invalid_receipt")
    return managed


def guide_fragment(name, local, want):
    # An older greenfield checkout can be several additions behind. Preserve
    # its exact leading paragraphs and manage only the missing guidance.
    if name.startswith("AGENTS."):
        for paragraph in local.strip().split(b"\n\n"):
            first, separator, rest = want.partition(b"\n\n")
            if not separator or paragraph != first:
                break
            want = rest
    return START.encode() + b"\n" + want + END.encode()


def project_files(files, root, remove=False):
    """Render only owned fragments. Keep preceding and following local bytes intact."""
    previous = owned(files)
    managed, output = {}, {}
    mandate = charter(root)
    skill = (root / "skills/millwright/SKILL.md").read_bytes()
    targets = {name: skill for name in SKILLS}
    targets["AGENTS.md"] = (mandate + "\n").encode()
    if "AGENTS.override.md" in files:
        targets["AGENTS.override.md"] = targets["AGENTS.md"]
    # Avoid shadowing a project's existing .claude/CLAUDE.md with a new root file.
    for name in [n for n in CLAUDE if n in files] or [CLAUDE[0]]:
        targets[name] = b"@AGENTS.md\n" if name == CLAUDE[0] else b"@../AGENTS.md\n"
    for name in PATHS[:-1]:
        before = files.get(name)
        want = targets.get(name)
        entry = previous.get(name)
        if remove and not entry:
            continue
        if entry and before is not None:
            if entry["mode"] == "file":
                require(digest(before) == entry["sha256"], "modified_managed_file", name)
                if name in CLAUDE:
                    require(before == want, "invalid_receipt", name)
                elif name in GUIDES:
                    require(before.startswith(b"# Rule 1. Don't fight the Bitter Lesson.") and b"Delegated ownership" in before,
                            "invalid_receipt", name)
                else:
                    require(before.startswith(b"---\nname: millwright\n"), "invalid_receipt", name)
                before = None
            else:
                require(name in GUIDES and before.count(START.encode()) == before.count(END.encode()) == 1,
                        "modified_managed_block", name)
                left, start, rest = before.partition(START.encode())
                body, end, right = rest.partition(END.encode())
                block = start + body + end
                require(end and digest(block) == entry["sha256"], "modified_managed_block", name)
                if remove:
                    # Only remove the separator we supplied with this block.
                    output[name] = left.removesuffix(b"\n\n") + right.removeprefix(b"\n")
                    continue
                fragment = guide_fragment(name, left, want)
                output[name] = left + fragment + right
                managed[name] = dict(mode="block", sha256=digest(fragment))
                continue
        if remove or want is None:
            output[name] = None
        elif before is None:
            output[name] = want
            managed[name] = dict(mode="file", sha256=digest(want))
        elif name in SKILLS:
            require(before == want, "skill_collision", name)
        else:
            text = before.decode()
            require(START not in text and END not in text, "unowned_block", name)
            if name in CLAUDE:
                if any(line.strip() in (want.decode().strip(), "@./" + want.decode().strip()[1:])
                       for line in text.splitlines()):
                    continue
            elif text.strip().startswith(mandate):
                continue
            fragment = guide_fragment(name, before, want)
            output[name] = before + b"\n\n" + fragment + b"\n"
            managed[name] = dict(mode="block", sha256=digest(fragment))
    # Reformatting a receipt leaves the managed bytes unchanged.
    if managed != previous or remove:
        output[RECEIPT] = (json.dumps(dict(schema=1, managed=managed), indent=2, sort_keys=True)
                           + "\n").encode() if managed else None
    return {k: v for k, v in output.items() if files.get(k) != v}


def inspect(files, root):
    """Compare the committed integration with the same preview used in a checkout."""
    try:
        edits = project_files(files, root)
        managed = owned(files)
        # An initial installation is also a nonempty plan. It is not an upgrade.
        drift = ("behind" if edits else "current") if managed else "unmanaged"
        after = {name: digest(data) if data is not None else None for name, data in edits.items()}
        result = dict(state="update" if edits else "current", paths=list(edits), drift=drift, after=after)
        if "AGENTS.md" in managed and "AGENTS.md" in files:
            result["mandate"] = "behind" if "AGENTS.md" in edits else "current"
        if managed.keys() - files.keys():
            result.update(drift="unknown", reason="missing_managed_path")
        elif managed and (edits.keys() - managed.keys() - {RECEIPT}):
            result.update(drift="unknown", reason="new_integration_path")
        return result
    except (Error, ValueError, RecursionError) as exc:
        reason = exc.code if isinstance(exc, Error) else "invalid_receipt"
        result = dict(state="conflict", reason=reason, drift="unknown")
        if reason in ("modified_managed_block", "modified_managed_file"):
            before = files[exc.message]
            if reason == "modified_managed_block" and (
                before.count(START.encode()) != 1 or before.count(END.encode()) != 1
                or before.find(END.encode()) < before.find(START.encode())
            ):
                return result
            result.update(drift="customized", path=exc.message)
            if exc.message == "AGENTS.md":
                result["mandate"] = "customized"
        return result


def read(root, name):
    path = root
    for part in Path(name).parts:
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if path != root / name:
            require(stat.S_ISDIR(info.st_mode), "unsafe_path", name)
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 1 << 20, "unsafe_path", name)
    return path.read_bytes()


def replace(root, name, content, mode):
    path = root / name
    if content is None:
        path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(content)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def apply(root, files, changes):
    written = []
    try:
        for name, content in changes.items():
            require(read(root, name) == files.get(name), "stale_plan", name)
            mode = (root / name).stat().st_mode & 0o777 if name in files else 0o644
            replace(root, name, content, mode)
            written.append((name, mode))
        for name in PATHS:
            require(read(root, name) == changes.get(name, files.get(name)), "readback_failed", name)
    except (Error, OSError):
        for name, mode in reversed(written):
            if read(root, name) == changes[name]:
                replace(root, name, files.get(name), mode)
        raise


def seed(path, root):
    apply(path, {}, project_files({}, root))


def checkout(op, args):
    require(op in ("embed.plan", "embed.status", "embed.apply", "embed.context"), "unknown_operation")
    allowed = {"root"}
    if op == "embed.context":
        allowed.add("query")
    elif op != "embed.status":
        allowed.add("remove")
        if op == "embed.apply":
            allowed.add("expected")
    require(set(args) <= allowed and isinstance(args.get("root", "."), str)
            and type(args.get("remove", False)) is bool, "invalid_arguments")
    require(args.get("root", ".").strip(), "checkout_root_required")
    root = Path(args.get("root", ".")).resolve(strict=True)
    require(root.is_dir() and not (root / ".git").is_symlink()
            and ((root / ".git").is_dir() or (root / ".git").is_file()), "checkout_root_required")
    if op == "embed.context":
        from embedded_context import context
        return context(root, args.get("query"))
    files = {name: data for name in PATHS if (data := read(root, name)) is not None}
    remove = args.get("remove", False)
    changes = project_files(files, ROOT, remove)
    plan = [dict(path=name, action="remove" if data is None else "update" if name in files else "create",
                 after=digest(data) if data is not None else None) for name, data in changes.items()]
    token = digest([str(root), remove, {k: digest(v) for k, v in files.items()}, plan])
    if op == "embed.apply":
        require(args.get("expected") == token, "stale_plan")
        apply(root, files, changes)
    if op == "embed.plan":
        for change in plan:
            after = changes[change["path"]]
            if after is not None:
                text = after.decode()
                if change["path"] in GUIDES and START in text:
                    text = text.partition(START)[2].partition(END)[0].strip()
                change["content"] = text
    return dict(state=("removed" if remove else "current") if not changes or op == "embed.apply" else "changes",
                root=str(root), changes=plan, expected=token, applied=op == "embed.apply")


if __name__ == "__main__":
    q = json.load(sys.stdin)
    try:
        require(set(q) == {"schema", "op", "args"}, "invalid_arguments")
        result = checkout(q["op"], q["args"])
        print(canonical(dict(schema=1, ok=True, reason="ok", result=result)))
    except (Error, OSError, ValueError, RecursionError) as exc:
        reason = exc.code if isinstance(exc, Error) else "invalid_checkout"
        print(canonical(dict(schema=1, ok=False, reason=reason, message=str(exc),
                             next="Review the checkout and run embed plan again.")))
