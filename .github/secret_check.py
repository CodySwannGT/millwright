#!/usr/bin/env python3
"""Stop a credential before it leaves the computer, and again in CI. Both run this one file.

  python3 .github/secret_check.py install          Check every commit and push in this clone and its worktrees
  python3 .github/secret_check.py remove           Undo that
  python3 .github/secret_check.py commits OLD NEW  Check the commits in NEW that OLD does not have

Git runs the installed copies as pre-commit and pre-push. The result is 0 for clean, 1 for a possible
credential and 2 when nobody can say. Git and CI stop at 1 and 2. A value that was found is never printed.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

# The scanner is named only here. To use another one, replace these three and `_findings`.
SCANNER = "gitleaks"
FOUND = 3  # Its usual 1 also means that it failed.
EXCEPTION = "add gitleaks:allow in a comment on that line, with the reason"

HOOKS = ("pre-commit", "pre-push")
OURS = "Stop a credential before it leaves the computer, and again in CI."
SECONDS = 60  # It takes about one. A busy computer must not stop a release.
# What a person set for reading diffs must not hide a change from the scanner.
PLAIN = {"color.ui": "false", "color.diff": "false", "diff.noprefix": "false", "diff.mnemonicPrefix": "false",
         "format.pretty": "medium", "log.date": "default", "log.decorate": "false", "log.showRoot": "true",
         "log.showSignature": "false"}


class Unsure(Exception):
    """The check could not be made, so nothing passes."""


def _env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("GITLEAKS_")}
    start = int(env.get("GIT_CONFIG_COUNT") or 0)
    for i, (key, value) in enumerate(PLAIN.items(), start):
        env.update({f"GIT_CONFIG_KEY_{i}": key, f"GIT_CONFIG_VALUE_{i}": value})
    return dict(env, GIT_CONFIG_COUNT=str(start + len(PLAIN)), GIT_TERMINAL_PROMPT="0")


def _run(args, until, text=None):
    """Run one command within the time that is left. Whatever it started ends with it."""
    with subprocess.Popen(args, stdin=subprocess.PIPE if text else subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, env=_env(), text=True, errors="replace",
                          start_new_session=True) as p:
        try:
            out, _ = p.communicate(text, timeout=max(0.1, until - time.monotonic()))
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            raise Unsure(f"{Path(args[0]).name} took too long. Try again when the computer is less busy.") from None
    return p.returncode, out.strip()


def _git(until, *args):
    code, out = _run(["git", *args], until)
    if code:
        raise Unsure(f"git {args[0]} failed: {out[-300:]}")
    return out


def _scanner():
    # Programs with a window often start Git without the search path of a terminal.
    places = [os.environ.get("PATH", ""), str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin"]
    path = shutil.which(SCANNER, path=os.pathsep.join(places))
    if not path:
        raise Unsure(f"{SCANNER} is not installed. Install it, for example with: brew install {SCANNER}")
    return path


def _findings(until, *what):
    """Where the scanner sees a possible credential. It first has to find a planted one."""
    root = Path(_git(until, "rev-parse", "--show-toplevel"))
    config = root / ".gitleaks.toml"
    scanner = [_scanner(), *(["--config", str(config)] if config.is_file() else []), "--no-banner", "--redact",
               "--exit-code", str(FOUND)]
    planted = "ghp" + "_" + hashlib.sha256(b"not a credential").hexdigest()[:36]
    code, out = _run([*scanner, "stdin"], until, f'token = "{planted}"\n')
    if code != FOUND:
        raise Unsure(f"{SCANNER} did not notice a planted credential. Check its version and .gitleaks.toml. "
                     + out.replace(planted, "")[-300:])
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "report.json"
        code, out = _run([*scanner, "--report-format", "json", "--report-path", str(report), "git", *what, str(root)],
                         until)
        if code not in (0, FOUND):
            raise Unsure(f"{SCANNER} failed: {out[-300:]}")
        rows = json.loads(report.read_text() or "[]") or []
    if bool(rows) != (code == FOUND):
        raise Unsure(f"{SCANNER} did not say what it found.")
    return sorted({(r["Commit"][:9], r["File"], r["StartLine"], r["RuleID"]) for r in rows})


def _commits(until, new, old):
    """Check commits one by one, so that a credential which a later one removed is found too."""
    every = [*new, *(["--not", *old] if old else [])]
    if _git(until, "rev-list", "--count", *every) == "0":
        return []
    # A merge is compared with what Git would have made of it, so only what a person changed in it counts.
    return _findings(until, "--log-opts", " ".join(["--diff-merges=remerge", "--no-textconv", *every]))


def _pushed(until, remote, lines):
    """What this remote does not have yet. Another remote having it proves nothing: that one may be private."""
    new, old = [], []
    for line in lines:
        _, local, _, there = line.split()
        if set(local) == {"0"}:
            continue  # A branch is deleted.
        new.append(local)
        if set(there) != {"0"} and _run(["git", "cat-file", "-e", there + "^{commit}"], until)[0] == 0:
            old.append(there)
    if remote in _git(until, "remote").splitlines():
        old.append(f"--remotes={remote}")
    return _commits(until, new, old) if new else []


def _hooks(until):
    folder = Path(_git(until, "rev-parse", "--path-format=absolute", "--git-path", "hooks"))
    for name in HOOKS:
        path = folder / name
        if path.is_symlink() or path.exists() and OURS not in path.read_text(errors="replace"):
            raise Unsure(f"{path} belongs to something else. Nothing was changed.")
    return folder


def _install(until):
    folder, text = _hooks(until), Path(__file__).read_text()
    _scanner()
    folder.mkdir(exist_ok=True)
    for name in HOOKS:
        fresh = folder / f".{name}.{os.getpid()}"
        fresh.write_text(text)
        fresh.chmod(0o755)
        fresh.replace(folder / name)
    return f"Every commit and push in this clone and its worktrees is checked now ({folder})."


def _remove(until):
    for name in HOOKS:
        (_hooks(until) / name).unlink(missing_ok=True)
    return "Commits and pushes in this clone are no longer checked here. CI still checks them."


ADVICE = {
    "pre-commit": "Nothing was committed. Take it out, stage the file again and commit.",
    "pre-push": "Nothing was pushed. Take it out of the commit named here. A newer commit does not remove it.",
    "commits": "It has already left the computer. Revoke it first, then take it out.",
}


def main():
    called = Path(sys.argv[0]).name
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seconds", type=int, default=SECONDS, help="give up after this long")
    parser.add_argument("do", choices=("install", "remove", "commits", *HOOKS))
    parser.add_argument("rest", nargs="*")
    a = parser.parse_args([called, *sys.argv[1:]] if called in HOOKS else None)
    until = time.monotonic() + a.seconds
    try:
        if a.do in ("install", "remove"):
            print((_install if a.do == "install" else _remove)(until))
            return 0
        if a.do == "pre-commit":
            found = _findings(until, "--pre-commit", "--staged")
        elif a.do == "pre-push":
            found = _pushed(until, a.rest[0], sys.stdin.read().splitlines())
        else:
            old, new = a.rest
            found = _commits(until, [_git(until, "rev-parse", "--verify", new + "^{commit}")],
                             [_git(until, "rev-parse", "--verify", old + "^{commit}")])
    except (Unsure, OSError, ValueError, KeyError, TypeError, IndexError) as e:
        why = str(e) if isinstance(e, Unsure) else f"{type(e).__name__}: {e}"
        print(f"Secret check: stopped, because it could not check. {why}", file=sys.stderr)
        return 2
    if not found:
        return 0
    print("Secret check: stopped. This looks like a credential:", file=sys.stderr)
    for commit, path, line, rule in found[:20]:
        print(ascii(f"{path}:{line}")[1:-1] + f" ({rule}{', commit ' + commit if commit else ''})", file=sys.stderr)
    if len(found) > 20:
        print(f"and {len(found) - 20} more", file=sys.stderr)
    print(f"{ADVICE[a.do]}\nIf it is not a credential, {EXCEPTION}.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
