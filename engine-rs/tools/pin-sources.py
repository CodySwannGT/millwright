"""Record the Python source each Rust port was translated from: engine-rs/ported.json.

    python3 -I -B engine-rs/tools/pin-sources.py            # check: exit 1 listing stale ports
    python3 -I -B engine-rs/tools/pin-sources.py --update F  # re-pin F (engine/NAME.py) after porting its change
    python3 -I -B engine-rs/tools/pin-sources.py --route F WHAT  # F's change since its pin goes to Python

A port is stale when its Python file changed after it was pinned (for example a merged fix on main).
Re-port the change, prove it with the module's vectors and shadow fixtures, then re-pin. Or route
it: make every path that reaches the change hand the request to Python before any effect, with
`mw_engine::routed("NAME")` (a named fallback), and record it in engine-rs/routed.json with
--route. The pin keeps naming what Rust implements; the routed entry names the Python it hands
over to, and goes stale in turn when that file changes again. Each routed entry blocks step 6
(removing the Python engine) until its change is ported and the file re-pinned, which drops it.
"""
import hashlib, json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PINS = ROOT / "engine-rs" / "ported.json"
ROUTED = ROOT / "engine-rs" / "routed.json"
# Rust files that are not a port of one Python module of the same name.
EXTRA = {"core": ["engine/core.py", "engine/controller.py"]}
SKIP = {"mod", "testkit", "twin", "embedded_context_unicode"}


# Operator commands ported into the `millwright` binary (src/), by the scripts they translate.
CLI = {
    "src/ci.rs": ["scripts/ci_baseline.py", "scripts/ci_outcomes.py"],
    "src/ci/collect.rs": ["scripts/ci_collect.py"],
    "src/session.rs": ["scripts/session.py", "scripts/agent_usage.py"],
    "src/gateway.rs": ["scripts/gateway.py", "scripts/gateway_remote.py"],
    "src/mcp.rs": ["examples/product/mcp_stdio.py"],
    "src/operator.rs": ["scripts/operator_agent.py"],
    "src/enroll.rs": ["scripts/enroll.py", "scripts/factory_common.py", "scripts/factory_login.py"],
    "src/enroll/github.rs": ["scripts/enroll_github.py"],
    "src/enroll/placement.rs": ["scripts/enroll_placement.py"],
    "src/evidence.rs": ["scripts/evidence_page.py"],
    "src/review.rs": ["scripts/reviewer.py"],
    "src/quality.rs": ["scripts/quality_gate.py"],
}


def sources():
    for rs in sorted((ROOT / "engine-rs/mw-engine/src/ops").glob("*.rs")):
        if rs.stem not in SKIP:
            yield from EXTRA.get(rs.stem, [f"engine/{rs.stem}.py"])
    for scripts in CLI.values():
        yield from scripts


def digest(name):
    # Prefixed, so that a bare 64-digit hex value beside a name such as access.py does not read as a key.
    return "sha256:" + hashlib.sha256((ROOT / name).read_bytes()).hexdigest()


def save(path, data):
    path.write_text(json.dumps(dict(sorted(data.items())), indent=1) + "\n")


def main():
    pins = json.loads(PINS.read_text()) if PINS.exists() else {}
    routed = json.loads(ROUTED.read_text()) if ROUTED.exists() else {}
    if sys.argv[1:2] == ["--update"]:
        for name in sys.argv[2:] or list(sources()):
            pins[name] = digest(name)
            routed.pop(name, None)
        save(PINS, pins)
        save(ROUTED, routed)
        return 0
    if sys.argv[1:2] == ["--route"] and len(sys.argv) == 4:
        name, what = sys.argv[2], sys.argv[3]
        routed[name] = dict(sha256=digest(name), what=what)
        save(ROUTED, routed)
        return 0
    missing = [n for n in sources() if n not in pins]
    stale = [n for n, d in pins.items() if not (ROOT / n).exists() or (digest(n) != d and n not in routed)]
    moved = [n for n, r in routed.items() if n not in pins or not (ROOT / n).exists() or digest(n) != r["sha256"]]
    for n in missing:
        print("not pinned:", n)
    for n in stale:
        print("stale port:", n)
    for n in moved:
        print("stale routing (port the change, or route it again):", n)
    if routed and not (missing or stale or moved):
        print(f"{len(routed)} routed to Python; each blocks step 6 until ported (engine-rs/routed.json)")
    return 1 if missing or stale or moved else 0


if __name__ == "__main__":
    sys.exit(main())
