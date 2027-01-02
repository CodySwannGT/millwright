"""Stop a change that loses a test which an earlier version had. A release refuses such a change, late, and then has to
start again under a new number.

The earlier versions are the newest one with a tag and every one that reached main after it, published or not. A test
that came to main since then may still change its name. Run it in a repository with its whole history and its tags.
"""
import io
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import tomllib

HERE = Path(__file__).resolve().parent
CHECKS = ".github/workflows/checks.yml"
sys.path[:0] = [str(HERE), str(HERE.parent / "tests")]
from left_out import listed
from test_case_listing import listing


def git(root, *args):
    done = subprocess.run(["git", "-C", root, *args], capture_output=True)
    if done.returncode:
        raise SystemExit(f"Kept tests: stopped, because it could not compare. {done.stderr.decode().strip()}")
    return done.stdout


def number(root, commit):
    return tomllib.loads(git(root, "show", commit + ":Cargo.toml").decode())["package"]["version"]


def versions(root):
    """The commit of each earlier version, by its number."""
    tag = git(root, "describe", "--tags", "--abbrev=0", "--match", "v[0-9]*", "HEAD").decode().strip()
    found = {tag[1:]: tag}
    # Without merges: one that takes main into a branch raises the version there, and that is no version of its own.
    log = git(root, "rev-list", "--reverse", "--full-history", "--no-merges", tag + "..HEAD", "--", "Cargo.toml")
    for commit in log.decode().split():
        version = number(root, commit)
        if version != number(root, commit + "^"):
            found[version] = commit
    return found


def names(root):
    """Every test, and every entry of the list in checks.yml."""
    tests = {name for path in sorted((root / "tests").glob("test*.py")) for name in listing(path)}
    return tests, set(listed((root / CHECKS).read_text()))


def names_at(root, commit):
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=io.BytesIO(git(root, "archive", commit, "tests", CHECKS))) as files:
            files.extractall(tmp, filter="data")
        return names(Path(tmp))


def main(root):
    now = names(root)
    earlier = versions(root)
    gone = [{}, {}]
    for version, commit in earlier.items():
        for lost, before, after in zip(gone, names_at(root, commit), now, strict=True):
            lost.update({name: version for name in before - after})
    for lost, what in zip(gone, ("Tests that are gone", f"Entries that are gone from the list in {CHECKS}"), strict=True):
        if lost:
            print(what + ", with the last version that had them:")
            print(*(f"  {name} ({version})" for name, version in sorted(lost.items())), sep="\n")
    if any(gone):
        raise SystemExit("Kept tests: stopped. A release refuses this. Keep each of them under its old name, word for word, "
                         "and add new ones beside it.")
    print(f"Kept tests: all tests of {', '.join(earlier)} are still there, {len(now[0])} now")


if __name__ == "__main__":
    main(Path.cwd())
