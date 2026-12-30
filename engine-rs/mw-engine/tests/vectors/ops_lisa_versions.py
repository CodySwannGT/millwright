"""Vectors for engine/ops_lisa_versions.py.
Run: python3 -I -B engine-rs/mw-engine/tests/vectors/ops_lisa_versions.py"""

import json
import math
import pathlib
import random
import shutil
import struct
import sys
import tempfile
from datetime import datetime

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from common import CLOCK, outcome  # noqa: E402

import ops_lisa_versions as lv  # noqa: E402

rng = random.Random(20261230)
sys.setrecursionlimit(20000)


def surrogate(s):
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in s)


def tagged(v, depth=0):
    """A parsed value with ints, floats and key order explicit; None where Rust falls back."""
    if depth > 256:
        raise OverflowError
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, int):
        return {"int": str(v)}
    if isinstance(v, float):
        return {"float": struct.pack(">d", v).hex()}
    if isinstance(v, str):
        if surrogate(v):
            raise OverflowError
        return v
    if isinstance(v, list):
        return [tagged(x, depth + 1) for x in v]
    if isinstance(v, dict):
        if any(surrogate(k) for k in v):
            raise OverflowError
        return {"dict": [[k, tagged(x, depth + 1)] for k, x in v.items()]}
    raise TypeError(type(v))


def parse(data, bun):
    try:
        value = lv.document(data, bun)
    except (ValueError, RecursionError):
        return "value"
    try:
        # A string: serde_json reads at most 128 levels of nesting.
        return {"ok": json.dumps(tagged(value), separators=(",", ":"), ensure_ascii=False)}
    except OverflowError:
        return "fallback"


# document: hand-written texts, then mutations of them.
texts = [
    '{}', '[]', '{"a": 1}', ' {"a": [1, 2.5, -0, -0.0, 1e400, -1e400, 1E-5, 0.1]} ', '{"a": NaN}',
    '{"a": Infinity, "b": -Infinity}', '{"a": 1, "a": 2}', '{"a": {"b": 1, "b": 2}}',
    '{"a": "\\u00e9\\ud83d\\ude00"}', '{"a": "\\ud800"}', '{"a": "\\ud800\\u0041"}', '{"a": "\\udc00"}',
    '{"a": "x\ty"}', '{"a": "x\\ty"}', '{"a": "\\x"}', '{"a": "\\u12"}', '{"a": "\\u12G4"}',
    '{"a": 01}', '{"a": 1.}', '{"a": .5}', '{"a": 1e}', '{"a": 1e+}', '{"a": -}', '{"a": +1}',
    '{"a": tru}', '{"a": true, }', '{"a": [1, 2, ]}', '{,}', '{"a" 1}', '{"a": 1 "b": 2}', '"x"', '1',
    '{"a": 1} x', '\ufeff{}', '\ufeff\ufeff{}', '{"a": 123456789012345678901234567890}',
    '{"a": ' + "9" * 4300 + '}', '{"a": ' + "9" * 4301 + '}', '{"a": -' + "9" * 4301 + '}',
    '{"a": 1.5e308, "b": 5e-324, "c": 2.2250738585072014e-308, "d": 0.30000000000000004}',
    '{"\\u0000": "\\u001f"}', '{"a": "\x7f\x80"}', '{"a":\n\r\t 1}', '{"a": 1}\n', '{"a": [] }',
    '[' * 50 + ']' * 50, '{"a":' * 256 + '1' + '}' * 256, '{"a":' * 257 + '1' + '}' * 257, '[' * 3000 + ']' * 3000,
    '{"a": "\\/\\b\\f\\n\\r\\"\\\\"}', '{"é": 1, "e\u0301": 2}', '{"a": 1}\x00',
    '{"a": "unterminated}', '{"a": "\\', '{"a": "\\u', '{"a": 1', '', ' ', 'null', '{"a": null}',
    '{"a": [true, false, null]}', '{"a": -0.0e0}', '{"a": 1E400}', '{"a": -1E-400}',
]
jsonc = [
    '{"a": 1, // comment\n "b": 2,}', '{/* x */"a": [1, 2, /* y */],}', '{"a": "// not", "b": "/* no */"}',
    '{"a": 1 /* unterminated', '{"a": "x\\"// y", "b": 1,}', '{"a": [1,\u3000]}', '{"a": [1,\x1c]}',
    '// only comment\n{}', '{"a": 1,\n// trailing\n}', '{"a": "\\', '{"a": ",}"}', '{"a": 1}/**/',
    '{"a": "x\n// y", }', '{"a": 1}//', '{"a": 1,/* a */ /* b */}',
]
raw = [b'\xef\xbb\xbf{"a": 1}', b'{"a": "\xff"}', b'{"a": "\xed\xa0\x80"}', b'\xef\xbb\xbf\xef\xbb\xbf{}',
       b'{"a": 1}' + b' ' * 10, b'{"a": "\xc3\xa9"}', b'{"a": "\xf0\x9f\x98\x80"}']
alphabet = list('{}[]":,0123456789.eE+-tfnul /*\\\n\tNaIy') + ["\\u", "\u00e9", "\x01", "\ufeff"]
mutants = []
for seed in texts[:45] + jsonc:
    for _ in range(12):
        s = list(seed)
        for _ in range(rng.randint(1, 3)):
            op = rng.random()
            i = rng.randint(0, len(s))
            if op < 0.4 and s:
                del s[min(i, len(s) - 1)]
            elif op < 0.8:
                s.insert(i, rng.choice(alphabet))
            elif s:
                s[min(i, len(s) - 1)] = rng.choice(alphabet)
        mutants.append("".join(s))

documents = []
for text in texts + mutants:
    for bun in (False, True):
        data = text.encode("utf-8", "surrogatepass")
        documents.append([data.hex(), bun, parse(data, bun)])
for text in jsonc:
    data = text.encode()
    documents.append([data.hex(), True, parse(data, True)])
for data in raw:
    for bun in (False, True):
        documents.append([data.hex(), bun, parse(data, bun)])
documents.append([("{" + '"a":1,' * 10 + '"b":2}').encode().hex(), False,
                  parse(("{" + '"a":1,' * 10 + '"b":2}').encode(), False)])
big = b'{"a": "' + b"x" * (16 * 1024 * 1024) + b'"}'
documents.append(["oversize", False, parse(big, False)])


# isoformat: datetime.fromisoformat(...).isoformat()
def iso(s):
    try:
        return datetime.fromisoformat(s).isoformat()
    except ValueError:
        return None


seeds = [
    "2026-12-30", "20261230", "2026-12-30T12:34:56", "2026-12-30 12:34", "2026-12-30T12", "2026-12-30T1234",
    "2026-12-30T123456", "2026-12-30T12:34:56.789", "2026-12-30T12:34:56,7891234", "2026-12-30T12:34:56Z",
    "2026-12-30T12:34:56+05:30", "2026-12-30T12:34:56-0800", "2026-12-30T12:34:56+05:30:15.5",
    "2026-W53", "2026-W01-1", "2026W011", "2026W01", "2020-W53-7", "2021-W53", "2026-W01T12:00",
    "2026-12-31T24:00", "2026-12-31T24:00:01", "2026-02-29", "2024-02-29T00:00:00", "9999-12-31T24:00",
    "2026-00-00T24:00", "0000-01-01", "2026-13-01", "2026-12-30T25:00", "2026-12-30T12:60",
    "2026-12-30T12:34:56+24:00", "2026-12-30T12:34:56+23:59:59.999999", "2026-12-30T12:34:56+00:00:00.5",
    "2026-12-30T12:34:56-00:00", "2026-12-30T12:34:56+12:99", "2026-12-30T12:34:56.", "2026-12-30T12:34:56.1Z",
    "2026-12-30T12:34:56.1234567+01", "2026-12-30é12:34", "2026-12-30T", "2026-12-30x", "2026-12-301234",
    "2026-12-30T12:3456", "2026-12-30T1234:56", "2026-12-30T12:34:56Zx", "2026-12-30T12:34:56+0", "2026",
    "2026-1", "2026-12", "202612", "2026-W", "2026-W0", "2026-W01-", "2026-W01-8", "2026-W00", "2026W0112",
    "2026W01123", "2026-12-30T12:34:56+05", "2026-12-30T12+05", "2026-12-30T12Z", "2026-12-30T12:34Z",
    "2026-12-30T12:34:56.000000", "2026-12-30T00:00:00+00:00", "2026-12-30T12:34:56 ", " 2026-12-30",
    "2026-12-30T12:34:56+05:30:", "2026-12-30T12:34:56-05:30.5", "2026-12-30T12:34:56+0530",
    "2026-12-30T12:34:56+053015", "2026-12-30T12:34:56+05:30:15.123456789", "２０２６-12-30",
    "2026-12-30T12:34:56.123+05", "2026-12-30T1:2:3", "2026-12-30T12:34:5", "0001-01-01T00:00:00",
    "2026-12-30T12:34:56,", "2026-12-30T12:34,5", "2026-12-30T12,5",
]
iso_alphabet = list("0123456789-:TW .,+Z") + ["é", "\x00", "x"]
iso_cases = list(seeds)
for seed in seeds:
    for _ in range(25):
        s = list(seed)
        for _ in range(rng.randint(1, 2)):
            i = rng.randint(0, len(s))
            op = rng.random()
            if op < 0.35 and s:
                del s[min(i, len(s) - 1)]
            elif op < 0.7:
                s.insert(i, rng.choice(iso_alphabet))
            elif s:
                s[min(i, len(s) - 1)] = rng.choice(iso_alphabet)
        iso_cases.append("".join(s))
isoformats = [[s, iso(s)] for s in dict.fromkeys(iso_cases)]

# VERSION
versions = ["1.2.3", "1.2", "1.2.3-beta.1", "1.2.3+build", "1.2.3-a+b", "1.2.3-", "1.2.3+", "01.2.3",
            "1.2.3-a_b", "1.2.3 ", "v1.2.3", "1.2.3-é", "1.2.3--", "1.2.3+-.", "1.2.3-a+b+c", "١.2.3"]
version_vectors = [[v, bool(lv.VERSION.fullmatch(v))] for v in versions]


# receipt_info
def receipt(data):
    try:
        info = lv.receipt_info(data)
    except (ValueError, TypeError, RecursionError):
        return "value"
    return {"ok": info}


receipt_texts = [
    {"schema_version": 1, "lisa_version": "1.2.3", "applied_at": "2026-12-30T10:00:00Z", "apply_mode": "full",
     "stale_paths": []},
    {"schema_version": 1, "lisa_version": "1.2.3", "applied_at": "2026-12-30T10:00:00", "stale_paths": ["a"]},
    {"schema_version": 1, "lisa_version": "1.2.3", "applied_at": "bad"},
    {"schema_version": 1, "lisa_version": "1.2.3"},
    {"schema_version": 1, "lisa_version": "1.2.3", "applied_at": 5},
    {"schema_version": True, "lisa_version": "1.2.3", "applied_at": "2026-12-30"},
    {"schema_version": 2, "lisa_version": "1.2.3", "applied_at": "2026-12-30"},
    {"schema_version": 1, "lisa_version": "1.2", "applied_at": "2026-12-30"},
    {"schema_version": 1, "lisa_version": "1.2.3", "applied_at": "2026-12-30", "apply_mode": "partial"},
    {"schema_version": 1, "lisa_version": "1.2.3", "applied_at": "2026-12-30", "apply_mode": "postinstall-safe"},
    {"schema_version": 1, "lisa_version": "1.2.3", "applied_at": "2026-12-30", "stale_paths": "x"},
    {"schema_version": 1, "lisa_version": "1.2.3", "applied_at": "2026-12-30", "version": "1.2.4"},
    {"schema_version": 1, "lisa_version": "1.2.3", "applied_at": "2026-12-30", "lisaVersion": "1.2.3"},
    {"version": "2.0.0"}, {"lisaVersion": "2.0.0", "version": "2.0.0"}, {"lisaVersion": "2.0.0", "version": "1.0.0"},
    {"lisaVersion": 2}, {}, {"lisa_version": "1.2.3"}, {"apply_mode": "full"},
    {"version": "1." + "1" * 100 + ".1"},
]
receipts = [[json.dumps(r).encode().hex(), receipt(json.dumps(r).encode())] for r in receipt_texts]
for extra in [b"[]", b"{", b'{"version": "1.2.3", "version": "1.2.3"}', b'{"version": NaN}',
              b'{"schema_version": 1, "lisa_version": "1.2.3", "applied_at": "2026-12-30", "x": NaN}']:
    receipts.append([extra.hex(), receipt(extra)])


# gate_inventory
def wide(v):
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return not -2**63 <= v < 2**64
    if isinstance(v, dict):
        return any(wide(x) for x in v.values())
    if isinstance(v, list):
        return any(wide(x) for x in v)
    return False


def gates(raw, scripts):
    """Where Python's answer holds a lone surrogate or an integer beyond 64 bits, Rust declines."""
    result = outcome(lambda: lv.gate_inventory(raw, scripts))
    if parse(raw, False) == "fallback" or wide(result):
        return {"fallback": "gate value outside Rust's exact range"}
    return result


scripts = {"lint": "eslint .", "blank": "  ", "num": 5}
gate_texts = [
    {"gates": {"lint": {"pre-commit": "required"}}},
    {"gates": {"lint": {"pre-commit": {"level": "required", "run": "lint"}}}},
    {"gates": {"lint": {"pre-commit": {"level": "required", "run": "blank"}}}},
    {"gates": {"lint": {"pre-commit": {"level": "required", "run": "missing"}}}},
    {"gates": {"lint": {"pre-commit": {"level": "required", "run": ""}}}},
    {"gates": {"review": {"pr:merge": {"level": "optional", "await": "review ok", "posted_by": 42}}}},
    {"gates": {"review": {"pr:merge": {"level": "optional", "await": "review ok", "posted_by": True}}}},
    {"gates": {"review": {"pr:merge": {"level": "optional", "posted_by": 42}}}},
    {"gates": {"review": {"pr:merge": {"level": "optional", "await": "x", "posted_by": 2**70}}}},
    {"gates": {"review": {"pr:merge": {"level": "off", "await": "x", "posted_by": 1, "run": "lint"}}}},
    {"gates": {"Lint": {"x": "required"}, "lint": {"X": "required", "y": "maybe", "z": 5}}},
    {"gates": {"lint": {}, "test": [], "runner": "node"}},
    {"gates": {"runner": ""}}, {"gates": {"runner": 5}}, {"gates": []}, {"other": 1}, {"gates": {}},
    {"gates": {"a" * 101: {"x": "required"}, "a" * 100: {"x": "required"}}},
    {"gates": {"lint": {"pre:" + "x" * 65: "required", "pre:" + "x" * 64: "off", "pre:a b": "off"}}},
    {"gates": {"lint": {"pre-commit": {"level": "required", "extra": 1}}}},
    {"gates": {"lint": {f"m{i}": "off" for i in range(1030)}}},
    {"gates": {"lint": {"pre-commit": {"level": "required", "x": float("nan")}}}},
]
gate_vectors = [[json.dumps(g).encode().hex(), scripts, gates(json.dumps(g).encode(), scripts)] for g in gate_texts]
for extra in [b"{", b"[]", b'{"gates": {"a": {"b": "off"}}, "gates": 1}', b'{"gates": {"a": {"b": "\\ud800"}}}']:
    gate_vectors.append([extra.hex(), scripts, gates(extra, scripts)])


# installation: a repository snapshot plus node_modules on disk.
def install(spec):
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="mw-lisa-")).resolve()
    try:
        root = tmp / "repo"
        root.mkdir()
        for rel, content in spec.get("disk", {}).items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, dict) and "link" in content:
                path.symlink_to(content["link"])
            elif isinstance(content, dict) and "dir" in content:
                path.mkdir(exist_ok=True)
            else:
                path.write_bytes(content.encode() if isinstance(content, str) else bytes(content["size"]))
        snapshot = {k: v.encode() for k, v in spec.get("snapshot", {}).items()}
        sources = {k: str(root / v) if k == "receipt" and isinstance(v, str) else v for k, v in spec.get("sources", {}).items()}
        unknown = []
        result = outcome(lambda: lv.installation(root, snapshot, sources, unknown))
        return dict(result=result, unknown=unknown)
    finally:
        shutil.rmtree(tmp)


pkg = lambda **kw: json.dumps(kw)  # noqa: E731
installs = {
    "empty": {},
    "declared": {"snapshot": {"package.json": pkg(devDependencies={"@codyswann/lisa": "^1.2.3"},
                                                   scripts={"lisa:apply": "lisa apply", "x": "LISA", "y": "lisas",
                                                            "z": "x-lisa_", "w": "İsa", "v": "liſa", "u": 5})}},
    "locked": {"snapshot": {
        "package.json": pkg(dependencies={"@codyswann/lisa": "1.2.3"}),
        "package-lock.json": pkg(packages={"node_modules/@codyswann/lisa": {"version": "1.2.3"}}),
        "bun.lock": '{"packages": {"@codyswann/lisa": ["@codyswann/lisa@1.2.4", {}],}, // c\n}',
        ".lisa/apply-receipt.json": pkg(schema_version=1, lisa_version="1.2.3", applied_at="2026-12-30T00:00:00Z",
                                        apply_mode="full", stale_paths=[]),
        ".lisa/old-receipt.json": pkg(version="1.2.2"),
        ".lisa/bad-receipt.json": "{",
    }, "disk": {"node_modules/@codyswann/lisa/package.json": pkg(name="@codyswann/lisa", version="1.2.5")}},
    "legacy lock": {"snapshot": {
        "package.json": pkg(peerDependencies={"lisa": "1.0.0"}),
        "package-lock.json": pkg(dependencies={"lisa": {"version": 5}}),
    }},
    "identity": {"disk": {"node_modules/lisa/package.json": pkg(name="other", version="1.0.0")}},
    "linked": {"disk": {"real/package.json": pkg(name="lisa", version="1.0.0"),
                        "node_modules/lisa": {"link": "../real"}}},
    "too big": {"disk": {"node_modules/lisa/package.json": {"size": 1024 * 1024 + 1}}},
    "dir source": {"disk": {"node_modules/lisa/package.json": {"dir": True}}},
    "both packages": {"disk": {"node_modules/lisa/package.json": pkg(name="lisa", version="1.0.0"),
                               "node_modules/@codyswann/lisa/package.json": pkg(version="2.0.0")}},
    "bad manifest": {"snapshot": {"package.json": pkg(dependencies=[], scripts=[]),
                                  "yarn.lock": "", "bun.lockb": "", "pnpm-lock.yaml": ""}},
    "bad request": {"snapshot": {"package.json": pkg(dependencies={"lisa": "file:../x"},
                                                     devDependencies={"lisa": 5})}},
    "conflicts": {"snapshot": {"package.json": pkg(dependencies={"lisa": "1.0.0"}, devDependencies={"lisa": "2.0.0"}),
                               "package-lock.json": pkg(packages={"node_modules/lisa": {"version": "1.0.0"}}),
                               "bun.lock": pkg(packages={"lisa": ["lisa@2.0.0"]})}},
    "declaration gap": {"snapshot": {"package.json": pkg(dependencies={"lisa": "1.0.0"}),
                                     "package-lock.json": pkg(packages={"node_modules/lisa": {"version": "1.0.1",
                                                                                              "name": "lisa"}})}},
    "gates": {"snapshot": {".lisa.config.json": json.dumps({"gates": {"lint": {"pre-commit": "required"}}}),
                           "package.json": pkg(scripts={"lint": "x"})}},
    "gates absent": {"snapshot": {".lisa.config.json": "{}"}},
    "machine receipt": {"snapshot": {".lisa/receipt.json": pkg(version="1.0.0")},
                        "disk": {"m.json": pkg(version="1.0.1")}, "sources": {"receipt": "m.json"}},
    "machine missing": {"sources": {"receipt": "none.json"}},
    "machine type": {"sources": {"receipt": 5}},
    "bom": {"snapshot": {"package.json": "\ufeff" + pkg(dependencies={"lisa": "1.0.0"})}},
    "lock wrong name": {"snapshot": {"package-lock.json": pkg(packages={"node_modules/lisa": {"name": "x",
                                                                                              "version": "1.0.0"}})}},
    "lock not dict": {"snapshot": {"package-lock.json": pkg(packages=[]), "bun.lock": pkg(packages=5)}},
    "receipt mismatch": {"snapshot": {".lisa/receipt.json": pkg(version="1.0.0")},
                         "disk": {"node_modules/lisa/package.json": pkg(version="1.0.1")}},
    "surrogate": {"snapshot": {"package.json": '{"name": "\\ud800"}'}},
}
install_vectors = []
for name, spec in installs.items():
    if name == "surrogate":
        install_vectors.append([name, spec, "fallback"])
        continue
    install_vectors.append([name, spec, install(spec)])

out = dict(clock=CLOCK, documents=documents, isoformats=isoformats, versions=version_vectors, receipts=receipts,
           gates=gate_vectors, installations=install_vectors)
path = pathlib.Path(__file__).with_name("ops_lisa_versions.json")
path.write_text(json.dumps(out, ensure_ascii=True) + "\n")
print(f"{path.name}: {len(documents)} documents, {len(isoformats)} isoformats, {len(version_vectors)} versions, "
      f"{len(receipts)} receipts, {len(gate_vectors)} gates, {len(install_vectors)} installations")
assert not math.isnan(0.0)
