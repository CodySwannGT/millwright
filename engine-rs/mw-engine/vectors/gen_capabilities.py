"""Record capabilities.decode, validate and key outcomes for the Rust port (issue #234).

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/gen_capabilities.py
Synthetic inputs only. Writes vectors/capabilities.json.
"""

import base64
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "engine"))

import capabilities  # noqa: E402
from core import Error  # noqa: E402


def outcome(fn, *args):
    try:
        v = fn(*args)
        return {"ok": v.hex() if isinstance(v, bytes) else v}
    except Error as e:
        return {"error": e.code}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__}


def main():
    rng = random.Random(234)
    cases = []

    def case(fn, *args):
        cases.append({"fn": fn, "args": list(args), "expect": outcome(getattr(capabilities, fn), *args)})

    spki = bytes.fromhex("302a300506032b6570032100") + bytes(range(32))
    good = base64.b64encode(spki).decode()
    sig = base64.b64encode(bytes(range(64))).decode()
    for value in [good, sig, good[:-1], good + "=", good + "==", "=" + good, good.replace("A", "-"),
                  good[:20] + "\n" + good[20:], good[:20] + "é" + good[21:], 5, None, [good], "",
                  "A" * 129, "A" * 128, "AB==", "AB=", "AB", "ABC=", "ABC", "A===", "AB=A", "AB==A", "====",
                  "ABCD====", "AB=" + "=", "A=B=", sig[:-2] + "==", sig[:-2] + "A=", sig[:-3] + "=AA"]:
        for length in (44, 64, 1, 0, 2):
            case("decode", value, length)
    alphabet = "ABCDEFabcdef0123456789+/=-_ \n"
    for _ in range(3000):
        n = rng.choice([0, 1, 2, 3, 4, 5, 6, 7, 8, 43, 44, 59, 60, 61, 84, 85, 86, 87, 88])
        s = "".join(rng.choice(alphabet) for _ in range(n))
        if rng.random() < 0.5:
            s = base64.b64encode(rng.randbytes(rng.choice([1, 2, 3, 44, 64]))).decode()
            if rng.random() < 0.5 and s:
                i = rng.randrange(len(s))
                s = s[:i] + rng.choice(alphabet) + s[i + 1:]
        case("decode", s, rng.choice([1, 2, 3, 44, 64]))
    bad_key = base64.b64encode(bytes(44)).decode()
    sources = [
        None, [], "gateway", {}, {"kind": "none"}, {"kind": "none", "x": 1}, {"kind": None}, {"kind": 1},
        {"kind": "gateway", "subject": "ci-gw", "public": good},
        {"kind": "gateway", "subject": "ci-gw", "public": bad_key},
        {"kind": "gateway", "subject": "ci gw", "public": good},
        {"kind": "gateway", "subject": 5, "public": good},
        {"kind": "gateway", "subject": "ci", "public": sig},
        {"kind": "gateway", "subject": "ci", "public": good, "extra": 1},
        {"kind": "gateway", "subject": "ci"},
        {"kind": "read", "ref": "secret://vault/x"}, {"kind": "read", "ref": "secret://"},
        {"kind": "read", "ref": "a"}, {"kind": "read", "ref": ""}, {"kind": "read", "ref": "a b"},
        {"kind": "read", "ref": "x" * 200}, {"kind": "read", "ref": "x" * 201},
        {"kind": "read", "ref": "secret://" + "x" * 200}, {"kind": "read", "ref": "secret://" + "x" * 191},
        {"kind": "read", "ref": "secret://" + "x" * 192}, {"kind": "read", "ref": "a\n"},
        {"kind": "read", "ref": 5}, {"kind": "read"}, {"kind": "read", "ref": "a", "x": 1},
        {"kind": "read", "ref": "secret://a:b/c.d-e_f"}, {"kind": "read", "ref": "é"},
        {"kind": "check", "id": "lint"}, {"kind": "check", "id": "lint", "action": "x"},
        {"kind": "check"}, {"kind": "check", "id": "..a"}, {"kind": "check", "id": 3},
        {"kind": "integration", "id": "r1", "action": "sync"}, {"kind": "integration", "id": "r1"},
        {"kind": "integration", "action": "sync"}, {"kind": "integration", "id": "r1", "action": None},
        {"kind": "integration", "id": "r1", "action": "sync", "x": 2},
    ]
    for s in sources:
        case("validate", s)
    for args in [("p", "op", "prod"), ("p", "op", None), ("p", 1, "e"), ("", "a", "b"), ("a" * 100, "b", "c"),
                 ("a" * 101, "b", "c"), ("a.b", "c-d", "e_f"), ("a..b", "c", "d"), ("_a", "b", "c")]:
        case("key", *args)
    (HERE / "capabilities.json").write_text(
        "[\n" + ",\n".join(json.dumps(c, ensure_ascii=False, separators=(",", ":")) for c in cases) + "\n]\n")


main()
