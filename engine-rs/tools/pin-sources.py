"""Record the Python source each Rust port was translated from: engine-rs/ported.json.

    python3 -I -B engine-rs/tools/pin-sources.py            # check: exit 1 listing stale ports
    python3 -I -B engine-rs/tools/pin-sources.py --update F  # re-pin F (engine/NAME.py) after porting its change

A port is stale when its Python file changed after it was pinned (for example a merged fix on main).
Re-port the change, prove it with the module's vectors and shadow fixtures, then re-pin.
"""
import hashlib, json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PINS = ROOT / "engine-rs" / "ported.json"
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


def main():
    pins = json.loads(PINS.read_text()) if PINS.exists() else {}
    if sys.argv[1:2] == ["--update"]:
        for name in sys.argv[2:] or list(sources()):
            pins[name] = digest(name)
        PINS.write_text(json.dumps(dict(sorted(pins.items())), indent=1) + "\n")
        return 0
    missing = [n for n in sources() if n not in pins]
    stale = [n for n, d in pins.items() if not (ROOT / n).exists() or digest(n) != d]
    for n in missing:
        print("not pinned:", n)
    for n in stale:
        print("stale port:", n)
    return 1 if missing or stale else 0


if __name__ == "__main__":
    sys.exit(main())
