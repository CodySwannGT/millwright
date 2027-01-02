"""Write THIRD_PARTY.md from the Rust packages the shipped binary links, with their license texts.

    python3 -I -B engine-rs/tools/notices.py          write THIRD_PARTY.md
    python3 -I -B engine-rs/tools/notices.py --check  fail unless THIRD_PARTY.md is what it would write

The packages are the normal dependencies of `millwright` (`cargo tree -e normal`) on every target a package is built
for. Build tools and test helpers are not in the binary, so they are not listed. Each package's license texts come
from its own published files: for a choice of licenses (OR), the first of PREFERRED that it ships; otherwise every
license file it has. Any NOTICE file goes with it. Run `cargo fetch --locked` first, so that every target's
packages are on disk.
"""
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "THIRD_PARTY.md"
# The targets of the Linux and Mac packages, and of a build from source on either architecture.
TARGETS = ["x86_64-unknown-linux-gnu", "aarch64-unknown-linux-gnu", "aarch64-apple-darwin", "x86_64-apple-darwin"]
PREFERRED = ["MIT", "ISC", "Apache-2.0", "Zlib", "BSD-3-Clause", "0BSD", "Unlicense"]
# File name parts that say which license a file holds, for packages that offer a choice.
MARKS = {"MIT": "MIT", "ISC": "ISC", "Apache-2.0": "APACHE", "Zlib": "ZLIB", "0BSD": "0BSD", "Unlicense": "UNLICENSE",
         "BSD-3-Clause": "BSD-3"}
LICENSE_FILE = re.compile(r"(?i)^(licen[cs]e|copying|unlicense)([-._].*)?$")
NOTICE_FILE = re.compile(r"(?i)^notice([-._].*)?$")
# Sources that a package builds into the binary, with their own terms.
BUNDLED = {
    "zstd-sys": (["zstd/LICENSE"], "It builds the bundled zstd C library into the binary, under zstd's BSD license."),
    "libsqlite3-sys": ([], "It builds the bundled SQLite C library into the binary. SQLite is in the public domain."),
}

HEADER = """# Third-party notices

Millwright is distributed under the [Apache License 2.0](LICENSE). The following notices cover dependencies under \
their respective licenses.

The `millwright` binary links the Rust packages below, locked in Cargo.lock. This list covers every shipped target \
(Linux and macOS, x86_64 and arm64). For each package, it gives the license expression and the license text \
selected for it, with any notice the package carries. engine-rs/tools/notices.py writes this file, and Checks fails \
when it is out of date. Unicode data carries an additional notice. Node package versions and integrity hashes are \
in package-lock.json. Playwright and Playwright Core 1.58.2 are distributed under Apache-2.0, with LICENSE, NOTICE \
and third-party notices in the bundled modules. Optional fsevents is a macOS development dependency under MIT, \
excluded from the platform package. Git, age, OpenSSL, Python, Node, Chromium, Docker, OS services, native clients \
and images are separately provisioned under their own terms. No commercial agent access or redistribution \
entitlement is included.

Babel parser, types, helper-string-parser and helper-validator-identifier 7.29.7 are bundled under MIT with their \
LICENSE files in node_modules/@babel.
"""


def cargo(*args):
    return subprocess.run(["cargo", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout


def linked():
    """(name, version) of each registry package that the binary links on some target."""
    found = set()
    for target in TARGETS:
        out = cargo("tree", "--locked", "-p", "millwright", "-e", "normal", "--target", target, "--prefix", "none",
                    "-f", "{p}")
        for line in out.splitlines():
            name, version, *rest = line.split()
            if not any(r.startswith("(/") for r in rest):  # The workspace's own packages are Millwright's.
                found.add((name, version.removeprefix("v")))
    return found


def alternatives(expression):
    """The licenses one may choose from, each a list of licenses that all apply."""
    text = expression.replace("/", " OR ").replace("(", "").replace(")", "")
    return [[part.strip() for part in choice.split(" AND ")] for choice in text.split(" OR ")]


def texts(package):
    """The files whose text goes with this package: its selected license texts, then any notice."""
    folder = Path(package["manifest_path"]).parent
    names = sorted(p.name for p in folder.iterdir() if p.is_file())
    licenses = [n for n in names if LICENSE_FILE.match(n)]
    choices = alternatives(package["license"])
    chosen = licenses
    if len(choices) > 1:
        for license in sorted((c[0] for c in choices if len(c) == 1), key=lambda c: PREFERRED.index(c)
                              if c in PREFERRED else len(PREFERRED)):
            marked = [n for n in licenses if MARKS.get(license, license.upper()) in n.upper()]
            if marked:
                chosen = marked
                break
        else:
            raise SystemExit(f"{package['name']} {package['version']}: no file for any of {package['license']}: "
                             f"{licenses}")
    chosen = chosen + [n for n in names if NOTICE_FILE.match(n)] + BUNDLED.get(package["name"], ([], ""))[0]
    if not chosen:
        raise SystemExit(f"{package['name']} {package['version']} ships no license text ({package['license']})")
    # Without trailing spaces: a published program takes a release in with `git apply --whitespace=error`.
    return [(name, "\n".join(line.rstrip() for line in (folder / name).read_text(encoding="utf-8", errors="replace")
                             .strip("\n").splitlines())) for name in chosen]


def fenced(text):
    fence = "```"
    while fence in text:
        fence += "`"
    return f"{fence}\n{text}\n{fence}"


def document():
    wanted = linked()
    meta = json.loads(cargo("metadata", "--locked", "--format-version", "1",
                            *[a for t in TARGETS for a in ("--filter-platform", t)]))
    packages = {(p["name"], p["version"]): p for p in meta["packages"]}
    if missing := sorted(wanted - packages.keys()):
        raise SystemExit(f"Not in cargo metadata: {missing}")
    parts, seen = [HEADER], {}
    for key in sorted(wanted, key=lambda k: (k[0], [int(x) if x.isdigit() else x for x in re.split(r"[.+-]", k[1])])):
        package = packages[key]
        section = [f"## {key[0]} {key[1]}", package["license"]]
        if note := BUNDLED.get(key[0], ([], ""))[1]:
            section.append(note)
        for name, text in texts(package):
            if text in seen:
                section.append(f"{name}: the same text as {seen[text]}.")
            else:
                seen[text] = f"{name} of {key[0]} {key[1]}"
                section.append(f"{name}:\n\n{fenced(text)}")
        parts.append("\n\n".join(section) + "\n")
    unicode = (Path(__file__).parent / "unicode-license.txt").read_text().strip("\n")
    parts.append("## Unicode data\n\nThe engine's text tables are derived from the Unicode Character Database.\n\n"
                 f"{fenced(unicode)}\n")
    return "\n".join(parts), wanted


def listed(text):
    return {tuple(m.groups()) for m in re.finditer(r"^## (\S+) (\d\S*)$", text, re.M)}


def main(args):
    text, wanted = document()
    if args == ["--check"]:
        current = OUT.read_text() if OUT.exists() else ""
        have = listed(current)
        problems = [f"Linked but not in THIRD_PARTY.md: {' '.join(f'{n} {v}' for n, v in sorted(wanted - have))}"
                    if wanted - have else "",
                    f"In THIRD_PARTY.md but not linked: {' '.join(f'{n} {v}' for n, v in sorted(have - wanted))}"
                    if have - wanted else ""]
        if current != text:
            problems.append("THIRD_PARTY.md is not what engine-rs/tools/notices.py writes: run it, and commit the file")
        if problems := [p for p in problems if p]:
            raise SystemExit("\n".join(problems))
        print(f"THIRD_PARTY.md covers the {len(wanted)} packages the binary links")
    elif not args:
        OUT.write_text(text)
        print(f"Wrote THIRD_PARTY.md: {len(wanted)} packages")
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
