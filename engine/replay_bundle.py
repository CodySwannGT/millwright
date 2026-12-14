"""Owner-controlled, content-addressed checkout comparisons for a separate installation."""

import base64
import json
import os
from pathlib import Path
import stat
import tempfile

from core import Error, canonical, digest, require
from delivery_checks import PYTHON, RUNTIME, SECRET

LIMIT = 24 << 20
ARMS = ("affected", "base", "candidate")
THRESHOLD = "per-item queries to one, largest cart median improvement >=20%, no invariant failures"


def validate(recipe, diag):
    sizes, delays = recipe["sizes"], recipe["latencies"]
    require(
        set(recipe) == {"sizes", "latencies", "runs", "seed"}
        and isinstance(sizes, list) and 3 <= len(sizes) <= 8
        and all(type(s) is int and 1 <= s <= 128 for s in sizes)
        and len(set(sizes)) == len(sizes) and 1 in sizes and max(sizes) >= 10 and diag["size"] in sizes
        and isinstance(delays, list) and 2 <= len(delays) <= 3
        and all(type(x) in (int, float) and 0 <= x <= 3 for x in delays)
        and len(set(delays)) == len(delays) and 0 in delays and max(delays) >= 0.5
        and type(recipe["runs"]) is int and 3 <= recipe["runs"] <= 10
        and type(recipe["seed"]) is int and abs(recipe["seed"]) < 2**53,
        "invalid_recipe",
    )


def environment(c):
    return dict(image=PYTHON, isolation=RUNTIME,
                verifier=digest((c.root / "engine/economy_replay.py").read_bytes()),
                adapter=digest((c.root / "engine/economy_peer.py").read_bytes()),
                peer_command=["python3", "/tmp/peer.py"],
                boundary="separate filesystems and PID namespaces, shared loopback only",
                generator=digest((c.root / "engine/economy_probe.py").read_bytes()),
                policy=digest(Path(__file__).read_bytes()),
                command=["python3", "probe.py", "<canonical recipe>"],
                order=[*ARMS, *reversed(ARMS)], threshold=THRESHOLD)


def references(comparison):
    spec = comparison["spec"]
    return {spec["probe"], spec["peer"], *spec["source"].values(), *comparison["evidence"]}


def export(c, a):
    """Refuse overwrite. A detached digest must travel by a trusted channel."""
    require(set(a) == {"bundle", "output"}, "invalid_export")
    comp = c.need("comparison", a["bundle"])
    require(comp["state"] != "running" and comp.get("environment") == environment(c), "incomplete_bundle")
    objects = {}
    for ref in references(comp):
        data = c.read(ref)
        require(not SECRET.search(data), "sensitive")
        objects[ref] = base64.b64encode(data).decode("ascii")
    package = dict(schema=1, origin=c.instance, comparison=comp, objects=objects)
    raw = canonical(package).encode()
    require(len(raw) <= LIMIT, "input_limit")
    sha = digest(raw)
    path = Path(a["output"])
    require(path.is_absolute() and not path.resolve().is_relative_to(c.home), "external_path_required")
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(raw)
        tmp.flush()
        os.fsync(tmp.fileno())
        try:
            os.link(tmp.name, path)
        except FileExistsError:
            raise Error("destination_exists")
    return c.put("replay_export", sha, dict(bundle=comp["id"], sha256=sha, bytes=len(raw),
                 project=comp["spec"]["diagnostic"]["project"], classification="private source and evidence"))


def load(c, a):
    require(set(a) == {"file", "sha256"}, "immutable_bundle")
    path = Path(a["file"])
    require(path.is_absolute() and stat.S_ISREG(path.lstat().st_mode), "invalid_bundle_file")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        meta = os.fstat(stream.fileno())
        require(stat.S_ISREG(meta.st_mode) and meta.st_size <= LIMIT, "input_limit")
        raw = stream.read(LIMIT + 1)
    require(len(raw) <= LIMIT and digest(raw) == a["sha256"], "bundle_mismatch")
    package = json.loads(raw)
    require(canonical(package).encode() == raw and package["schema"] == 1, "invalid_bundle")
    comp, objects = package["comparison"], package["objects"]
    spec = comp["spec"]
    env = environment(c)
    require(comp["environment"] == env and spec["image"] == PYTHON
            and spec["threshold"] == THRESHOLD and spec["probe"] == env["generator"]
            and spec["peer"] == env["adapter"], "environment_changed")
    require(set(spec["source"]) == set(spec["refs"]) == set(ARMS)
            and set(objects) == references(comp)
            and comp["evidence"] == [s["raw"] for s in comp["samples"] if "raw" in s],
            "incomplete_bundle")
    validate(spec["recipe"], spec["diagnostic"])
    decoded = {}
    for ref, b64 in objects.items():
        data = base64.b64decode(b64, validate=True)
        require(digest(data) == ref and len(data) <= 2 << 20 and not SECRET.search(data), "object_mismatch")
        decoded[ref] = data
    for data in decoded.values():
        c.blob(data)
    # Never accept an imported pass as a local proof or dispatch it into the local queue.
    return spec, dict(origin=package["origin"], bundle=comp["id"], sha256=a["sha256"],
                      reported=comp["state"], original_evidence=comp["evidence"])
