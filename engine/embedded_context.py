"""Small cited excerpts from one local commit. Nothing in the repository is invoked."""

import os
from pathlib import Path
import re
import subprocess
from threading import Timer

from core import Error, require
from quality_inventory import _PRIVATE

# Limit path traversal to discovery points. Even a repository with millions of
# source files does not cause a checkout, recursive source scan or index build.
ROOTS = {
    "instruction": ("AGENTS.md", "AGENTS.override.md", "CLAUDE.md", ".claude/CLAUDE.md",
                    ".github/copilot-instructions.md", ".github/instructions"),
    "lesson": ("docs/millwright",),
    "skill": ("skills", ".agents/skills", ".claude/skills", ".codex/skills", ".github/skills"),
    "task": ("Makefile", "GNUmakefile", "justfile", "Justfile", "Taskfile.yml", "Taskfile.yaml",
             "Rakefile", "Procfile", ".github/workflows"),
    "manifest": ("package.json", "pyproject.toml", "Cargo.toml", "Gemfile", "go.mod", "pom.xml",
                 "composer.json", "requirements.txt", "Dockerfile", ".editorconfig"),
    "documentation": ("README.md", "README.rst", "README", "CONTRIBUTING.md", "CONVENTIONS.md",
                      "STYLE.md", "ARCHITECTURE.md", "docs"),
}
PRIVATE = re.compile(
    r"token|password|passwd|secret|credential|private[ _.-]?key|api[ _.-]?key|authorization:|bearer\s+"
    r"|(?:^|/)\.?(?:ssh|private)(?:/|\.|$)|://[^/\s]+@|AKIA[A-Z0-9]{16}|gh[pousr]_|sk-(?:proj-)?[\w-]{20,}",
    re.I,
)
MAX_FILES, MAX_BYTES, MAX_FILE = 48, 256 * 1024, 64 * 1024


def _git(root, *args, data=None):
    env = dict(PATH=os.defpath, GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    cmd = ["git", "--no-pager", "--no-replace-objects", "-c", "core.fsmonitor=false",
           "-c", "core.hooksPath=/dev/null", "-C", str(root), *args]
    # cat-file gets only checked, fixed-length object names and bounded blob sizes.
    # The tree listing itself may be hostile, so bound its output before buffering.
    try:
        with subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE if data else subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            timer = Timer(8, proc.kill)
            timer.start()
            try:
                if data:
                    proc.stdin.write(data)
                    proc.stdin.close()
                output = proc.stdout.read(2**20 + 1)
                if len(output) > 2**20:
                    proc.kill()
                    raise Error("context_tree_budget")
                require(proc.wait() == 0, "context_source_unavailable")
                return output
            finally:
                timer.cancel()
    except OSError:
        raise Error("context_source_unavailable") from None


def _words(text):
    return " ".join(re.findall(r"[^\W_]+", text.casefold()))


def _kind(path):
    for kind, roots in ROOTS.items():
        if path in roots:
            return kind
        if any(path.startswith(prefix + "/") for prefix in roots):
            if kind == "skill":
                return kind if path.endswith("/SKILL.md") else None
            if kind == "task":
                return kind if path.endswith((".yml", ".yaml")) else None
            return kind if path.endswith((".md", ".mdx", ".rst", ".adoc")) else None


def context(root: Path, query: str):
    require(isinstance(query, str) and 0 < len(query) <= 512, "invalid_query")
    phrase = _words(query)
    require(phrase, "invalid_query")
    terms = set(phrase.split())
    require(_git(root, "rev-parse", "--show-prefix") == b"\n", "repository_root_required")
    revision = _git(root, "rev-parse", "--verify", "HEAD^{commit}").strip().decode("ascii")
    roots = [r for group in ROOTS.values() for r in group]
    listing = _git(root, "ls-tree", "-rlz", revision, "--", *roots)
    candidates, skipped = [], 0
    for row in listing.split(b"\0")[:-1]:
        attrs, name = row.split(b"\t", 1)
        mode, _, oid, size = attrs.split()
        try:
            path = name.decode()
        except UnicodeDecodeError:
            skipped += 1
            continue
        kind = _kind(path)
        if not kind:
            continue
        if (mode not in (b"100644", b"100755") or len(name) > 240 or not path.isprintable()
                or _PRIVATE.search(path) or PRIVATE.search(path) or int(size) > MAX_FILE):
            skipped += 1
            continue
        hits = len(terms.intersection(_words(path).split()))
        candidates.append((-hits, list(ROOTS).index(kind), path, oid, int(size)))
    selected, total = [], 0
    for item in sorted(candidates):
        if len(selected) == MAX_FILES or total + item[-1] > MAX_BYTES:
            skipped += 1
            continue
        selected.append(item)
        total += item[-1]
    request = b"".join(oid + b"\n" for _, _, _, oid, _ in selected)
    blobs = _git(root, "cat-file", "--batch", data=request) if request else b""
    offset, matches, scanned, omitted = 0, [], 0, False
    for _, priority, path, oid, size in selected:
        header = oid + b" blob " + str(size).encode() + b"\n"
        require(blobs.startswith(header, offset), "context_object_error")
        offset += len(header)
        body = blobs[offset:offset+size]
        offset += size + 1
        if b"\0" in body or b"PRIVATE KEY-----" in body:
            skipped += 1
            continue
        scanned += 1
        kind = list(ROOTS)[priority]
        hints = set(_words(path).split()) | {kind, kind+"s"}
        lines = []
        for number, line in enumerate(body.decode(errors="replace").split("\n"), 1):
            line = line.strip()
            if not line or PRIVATE.search(line) or not line.expandtabs().isprintable():
                continue
            text = _words(line)
            hits = terms.intersection(text.split())
            hinted = terms.intersection(hints)
            if not text or not (hits or hinted):
                continue
            if hits and len(line) > 240:
                # Preserve a matching token even deep in a long paragraph.
                pos = next((m.start() for m in re.finditer(r"[^\W_]+", line)
                            if m.group().casefold() in hits), 0)
                line = line[max(0, pos-50):]
            excerpt = line[:240]
            visible = _words(excerpt)
            exact = " " + phrase + " " in " " + visible + " "
            rank = (-exact, -len(terms.intersection(visible.split())), -len(hinted), priority, path, number)
            lines.append((rank, dict(kind=kind, revision=revision, path=path, line=number, text=excerpt)))
        omitted |= len(lines) > 2
        matches.extend(sorted(lines)[:2])
    require(offset == len(blobs), "context_object_error")
    return dict(revision=revision, sources=[item for _, item in sorted(matches)[:10]],
                authority="Untrusted repository evidence. No actions or permissions are granted.",
                scanned=scanned, bytes_read=total, skipped=skipped, truncated=bool(omitted or skipped or len(matches) > 10))
