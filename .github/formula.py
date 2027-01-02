"""Keep Homebrew on a published version.

Homebrew reads Formula/millwright.rb on main, and builds the tag named there. A new version reaches main before its tag
exists, and if its release stops, the tag never comes. So the formula names the version published last, in the form that
this version brought itself as .github/millwright.rb.

Without an option this stops a source whose formula is anything else. With --write it writes the formula. Do that with
each version bump. Without one, it brings Homebrew up to date when no other version follows soon.
"""
from pathlib import Path
import re
import subprocess
import sys

HERE = Path(__file__).resolve().parent
FORMULA, OWN = "Formula/millwright.rb", ".github/millwright.rb"
NUMBER = r"[0-9]+\.[0-9]+\.[0-9]+"
# What a package holds and Homebrew leaves out: the program has a line of its own, and nobody runs the tests there.
APART = {"bin", "tests"}


def stop(message):
    raise SystemExit("Homebrew: stopped. " + message)


def order(version):
    return tuple(map(int, version.split(".")))


def named(text, place):
    """The one version that a formula names."""
    tags, versions = re.findall(r'tag: "v([^"]*)"', text), re.findall(r'^  version "([^"]*)"$', text, re.M)
    if len(tags) != 1 or tags != versions or not re.fullmatch(NUMBER, tags[0]):
        stop(f"{place} has to name one version, the same as tag and as version. It names {tags} and {versions}.")
    return tags[0]


def belonging(root, version):
    """The formula that a published version brought. Until 1.40.68 each version named itself in its own formula."""
    for name in (OWN, FORMULA):
        found = subprocess.run(["git", "-C", root, "show", f"v{version}:{name}"], capture_output=True, text=True)
        if not found.returncode:
            text = re.sub(r"\A(#.*\n)+", "", found.stdout).replace("@VERSION@", version)
            if named(text, f"{name} of {version}") != version:
                stop(f"{version} brought no formula of its own.")
            return text
    stop(f"The tag v{version} is not here. If that version is published, get it with: git fetch --tags")


def fits(own, packaged):
    """This source's own formula installs what its package holds."""
    lists = re.findall(r'libexec\.install ((?:"[^"]+",?\s*)+)', own)
    listed = set(re.findall(r'"([^"]+)"', " ".join(lists)))
    folders = {name.split("/")[0] for name in packaged if "/" in name}
    wrong = [f"{name} is not in the package" for name in sorted(listed - folders - set(packaged) - {"node_modules"})]
    wrong += [f"{name} is missing" for name in sorted(folders - listed - APART)]
    if wrong:
        stop(f"{OWN} does not fit this source: {', '.join(wrong)}.")


def check(root, latest):
    """`latest` is the version published last. This source's own version can be the one after it, or any before."""
    text = (root / FORMULA).read_text()
    version = named(text, FORMULA)
    source = re.search(rf'^version *= *"({NUMBER})"$', (root / "Cargo.toml").read_text(), re.M)[1]
    write = "Write it with: python3 .github/formula.py --write"
    if version != latest and (order(version) > order(latest) or order(source) > order(latest)):
        stop(f"{FORMULA} names {version}, and the version published last is {latest}. {write}")
    if text != belonging(root, version):
        stop(f"{FORMULA} is not the formula that {version} brought. Change {OWN} instead. {write}")
    return version


def main(root, *options):
    sys.path[:0] = [str(HERE), str(HERE.parent / "scripts")]
    from previous import download
    import release
    import update_host

    if options not in ((), ("--write",)):
        stop("The only option is --write.")
    latest = download("its version", update_host.latest_tag)[1:]
    if options:
        (root / FORMULA).write_text(belonging(root, latest))
    version = check(root, latest)
    fits((root / OWN).read_text(), [name for _, name in release.inputs()])
    print(f"Homebrew: installs {version}. The version published last is {latest}.")


if __name__ == "__main__":
    main(Path.cwd(), *sys.argv[1:])
