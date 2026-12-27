"""Portable protected comparisons. Candidate code only runs inside a networkless workload."""

import json
import math
import re
import statistics
import time

import replay_bundle

from core import Error, canonical, digest, now, require, uid
from delivery_checks import PYTHON, RUNTIME, cmd, tar
from operations import ECONOMY_REPLAY as OPS


def snapshot(c, path, sha):
    require(re.fullmatch("[0-9a-f]{40,64}", sha), "expected_commit")
    from knowledge import git

    require(int(git(path, "cat-file", "-s", sha + ":checkout.py")) <= 2 << 20, "input_limit")
    return c.blob(git(path, "cat-file", "blob", sha + ":checkout.py", binary=True))


def collect(c, source, probe, peer, recipe):
    # The only shared resource is the network namespace of a container started
    # with no interfaces except loopback. The reviewer owns all persistent state.
    payload = tar({"checkout.py": (0o444, c.read(source)), "peer.py": (0o444, c.read(peer))})
    driver = tar({"probe.py": (0o444, c.read(probe))})
    container = "mw-probe-" + uid()
    app = "mw-app-" + uid()
    runtime = ["--network=container:" + app if x == "--network=none" else x for x in RUNTIME]
    c.unlock()
    try:
        cmd("docker", "run", "--rm", "--name", app, *RUNTIME, "-d", PYTHON, "sleep", "150")
        cmd("docker", "exec", "-i", app, "tar", "xf", "-", "-C", "/tmp", stdin=payload)
        cmd("docker", "exec", "-d", app, "python3", "/tmp/peer.py")
        diagnostics = {}
        code, out = cmd(
            "docker", "run", "--rm", "--name", container, *runtime, "-i", PYTHON,
            "sh", "-ec", 'cd /tmp && tar xf - && python3 probe.py "$1"', "--",
            canonical(recipe), stdin=driver, timeout=90, check=False, diagnostics=diagnostics,
        )
    finally:
        try:
            cmd("docker", "rm", "-f", container, app, check=False)
        finally:
            c.lock()
    if code != 0:
        sample = dict(valid=False, error="probe_failed", log_digest=digest(out))
    else:
        try:
            sample = assess(c, json.loads(out), recipe)
        except (KeyError, TypeError, ValueError, IndexError, ZeroDivisionError):
            sample = dict(valid=False, error="invalid_sample", log_digest=digest(out))
    if diagnostics:
        sample["stderr"] = diagnostics
    return sample


def stats(values):
    return dict(
        n=len(values),
        median=statistics.median(values),
        p95=sorted(values)[math.ceil(0.95 * len(values)) - 1],
        sd=statistics.pstdev(values),
    )


def settled(row, buyers, items, fault, *, declined):
    """Count a payment only if the order, retry log and final callback all agree."""
    total = sum(100 + i for i in items)
    cart = repr(sorted(items))
    attempts = [[key, fault] for key in buyers for _ in range(2 if fault == "timeout" else 1)]
    if declined:
        attempts.append(["decline", "decline"])
    return (
        row["inventory_ok"] is True
        and row["reservations"] == len(items) * len(buyers)
        and row["orders"] == [[key, total, cart] for key in buyers]
        and row["effects"] == [[key, total] for key in buyers]
        and row["callbacks"] == [[key, 2, "paid"] for key in buyers]
        and row["paid"] == len(buyers)
        and row["tries"] == len(attempts)
        and row["attempts"] == attempts
    )


def last_item_settled(row):
    outcomes = row["samples"]
    if [s["key"] for s in outcomes] != ["1", "2"]:
        return False
    winner = [s["key"] for s in outcomes if s["actual"] == 101]
    return (len(winner) == 1 and sum(s["actual"] == "sold out" for s in outcomes) == 1
            and settled(row, winner, [1], "timeout", declined=False))


def assess(c, data, recipe):
    errors, batches, original = 0, True, True
    groups = {}
    cases = data["cases"]
    expected = {
        (size, d, w, n, r)
        for size in recipe["sizes"]
        for d in recipe["latencies"]
        for w, n in ((False, 1), (True, 1), (False, 2), (True, 2))
        for r in range(recipe["runs"])
    }
    import random

    for row in cases:
        size, delay, warm, n = row["size"], row["delay"], row["warm"], row["threads"]
        key = (size, delay, warm, n, row["run"])
        if key not in expected:
            raise ValueError
        expected.remove(key)
        if row["items"] != random.Random(recipe["seed"] + row["run"]).sample(range(256), size):
            raise ValueError
        total = sum(100 + i for i in row["items"])
        if not (
            len(set(row["items"])) == size
            and row["decline"]["actual"] == "declined"
            and row["repeat"]["actual"] == total
            and row["fault"] == ("timeout" if row["run"] % 2 == 0 else "ok")
            and [s["key"] for s in row["samples"]] == [str(j) for j in range(n)]
            and settled(row, [str(j) for j in range(n)], row["items"], row["fault"], declined=True)
        ):
            errors += 1
        for s in row["samples"]:
            errors += s["actual"] != total or s["stock_rows"] != size
            batches &= s["queries"] == 1
            original &= s["queries"] == size
            group = groups.setdefault(str(key[:4]), {"latency": [], "queries": [], "stock_rows": [], "sql_ms": []})
            group["stock_rows"].append(s["stock_rows"])
            group["sql_ms"].append(s["sql_ms"])
            group["latency"].append(s["elapsed_ms"])
            group["queries"].append(s["queries"])
    errors += not (last_item_settled(data["last_item"]) and data["overlap"] == ["101", "sold out"]
                   and data["charged"] == 1)
    valid = not expected and not errors
    largest = max(recipe["sizes"])
    timings = groups[str((largest, max(recipe["latencies"]), False, 1))]["latency"]
    return dict(
        valid=valid and data["interfaces"] == ["lo"],
        interfaces=data["interfaces"],
        errors=errors,
        single=batches,
        per_item=original,
        raw=c.blob(canonical(data).encode()),
        large=stats(timings),
        versions=[data[k] for k in ("python", "sqlite", "arch")],
        groups={k: {name: stats(seq) for name, seq in group.items()} for k, group in groups.items()},
    )


def handle(c, op, a):
    require(c.role == "owner", "denied")
    if op == "diagnostic.export":
        return replay_bundle.export(c, a)
    if op == "diagnostic.followup":
        comp = c.need("comparison", a["bundle"])
        latest = c.get("replay_status", comp["id"], {})
        return dict(bundle=comp["id"], local=comp["state"], exposure=latest.get("exposure", comp["exposure"]),
                    observations=[v for v in c.all("replay_outcome") if v["bundle"] == comp["id"]])
    if op == "diagnostic.capture":
        t = c.need("ticket", a["ticket"])
        require(
            all(type(a[k]) is int and 0 < a[k] <= 10**9 for k in ("size", "queries", "count")),
            "invalid_sample",
        )
        require(
            re.fullmatch("[a-zA-Z0-9._-]{1,80}", a["release"])
            and re.fullmatch("[a-f0-9]{40,64}", a["revision"]),
            "invalid_release",
        )
        data = {k: a[k] for k in ("ticket", "release", "revision", "count", "size", "queries")}
        release = c.need("release", a["release"])
        require(
            release["project"] == t["project"] and a["revision"] in release["manifest"]["pins"].values(),
            "wrong_revision",
        )
        return c.get("diagnostic", digest(data)) or c.put(
            "diagnostic",
            digest(data),
            dict(data, project=t["project"], actor=c.actor, operation="stock lookup"),
        )
    origin = None
    if op == "diagnostic.replay":
        spec, origin = replay_bundle.load(c, a)
    elif "bundle" in a:
        require(set(a) == {"bundle"}, "immutable_bundle")
        previous = c.need("comparison", a["bundle"])
        spec = previous["spec"]
        require(previous.get("environment") == replay_bundle.environment(c), "environment_changed")
        require(
            spec["image"] == PYTHON
            and spec["probe"] == digest((c.root / "engine/economy_probe.py").read_bytes()),
            "environment_changed",
        )
    else:
        diag = c.need("diagnostic", a["diagnostic"])
        project = c.need("project", diag["project"])
        name = a.get("repo", "app")
        path = project["mirrors"][name]
        t = c.need("ticket", diag["ticket"])
        cand = c.need("candidate", t["candidate"])
        require(a["candidate"] == cand["pins"][name] and a["base"] == cand["bases"][name], "stale_comparison")
        refs = dict(affected=diag["revision"], base=a["base"], candidate=a["candidate"])
        recipe = dict(
            sizes=a.get("sizes", [1, 10, 17, 40]),
            latencies=a.get("latencies", [0, 1]),
            runs=a.get("runs", 3),
            seed=a.get("seed", 71),
        )
        replay_bundle.validate(recipe, diag)
        spec = dict(
            diagnostic=diag,
            refs=refs,
            image=PYTHON,
            recipe=recipe,
            probe=c.blob((c.root / "engine/economy_probe.py").read_bytes()),
            peer=c.blob((c.root / "engine/economy_peer.py").read_bytes()),
            source={k: snapshot(c, path, sha) for k, sha in refs.items()},
            threshold=replay_bundle.THRESHOLD,
        )
    started = time.monotonic()
    bid = uid()
    kind = "independent_replay" if origin else "comparison"
    env = replay_bundle.environment(c)
    c.put(kind, bid, dict(spec=spec, state="running", origin=origin, environment=env))
    samples = []
    try:
        for order in (("affected", "base", "candidate"), ("candidate", "base", "affected")):
            for arm in order:
                result = collect(c, spec["source"][arm], spec["probe"], spec["peer"], spec["recipe"])
                samples.append(dict(result, arm=arm))
    except Error as ex:
        samples.append(dict(error=ex.code, valid=False))
    d = spec["diagnostic"]
    proved = (
        len(samples) == 6
        and all(s["valid"] for s in samples)
        and d["size"] > 1
        and d["queries"] == d["size"]
        and d["count"] > 1
        and all(s["single"] if s["arm"] == "candidate" else s["per_item"] for s in samples)
        and all(
            samples[j]["large"]["median"] < 0.8 * min(samples[i]["large"]["median"] for i in pair)
            for j, pair in [(2, (0, 1)), (3, (4, 5))]
        )
    )
    return c.put(
        kind,
        bid,
        dict(
            environment=env,
            origin=origin,
            spec=spec,
            samples=samples,
            seconds=time.monotonic() - started,
            reviewer=c.actor,
        independent_evaluator=env["verifier"],
            state="verified_locally" if proved else "unresolved",
            exposure="pending",
            evidence=[s["raw"] for s in samples if "raw" in s],
            spent_usd=0,
            rerun=("millwright diagnostic replay --file PATH --sha256 " + origin["sha256"]) if origin else 'millwright reproduce \'{"bundle":"' + bid + "\"}'",
            limits="SQLite and deterministic round-trip latency. Independent container for fixtures, databases, timing and counts. Local test payments only.",
        ),
    )


def gate(c, candidate):
    summaries = []
    for d in c.all("diagnostic"):
        if d["ticket"] != candidate["ticket"]:
            continue
        comparisons = [
            r
            for r in c.all("comparison")
            if r["spec"]["diagnostic"]["id"] == d["id"]
            and r["spec"]["refs"]["candidate"] in candidate["pins"].values()
        ]
        require(
            comparisons and comparisons[-1]["state"] == "verified_locally", "reproduction_required", d["id"]
        )
        r = comparisons[-1]
        spec = r["spec"]
        require(
            r.get("environment") == replay_bundle.environment(c)
            and spec["image"] == PYTHON
            and spec["probe"] == digest((c.root / "engine/economy_probe.py").read_bytes()),
            "environment_changed",
        )
        for ref in [*r["evidence"], *spec["source"].values(), spec["probe"], spec["peer"]]:
            c.read(ref)
        summaries.append(dict(bundle=r["id"], spec=digest(spec), evidence=r["evidence"]))
    return summaries


def observe(c, release, event):
    """Require eligible checkout traffic for a production conclusion, independently of local proof."""
    links = release["manifest"].get("reproductions", [])
    if not links:
        return True
    sample = event.get("checkout")
    if sample is not None:
        fields = {"release", "cohort", "at", "eligible", "queries", "completed", "declines",
                  "reservation_errors", "baseline_p95", "minimum_size"}
        require(isinstance(sample, dict) and set(sample) == fields
                and sample["release"] == release["id"]
                and sample["cohort"] == release["exposure"]
                and all(type(sample[k]) is int and 0 <= sample[k] <= 2**53 - 1 for k in fields - {"release"})
                and max(release["created"], now() - 300) <= sample["at"] <= now()
                and sample["eligible"] <= event.get("samples", 0)
                and sample["completed"] + sample["declines"] + sample["reservation_errors"] <= sample["eligible"]
                and sample["baseline_p95"] > 0, "invalid_telemetry")
    confirmed = True
    regression = False
    for link in links:
        comp = c.need("comparison", link["bundle"])
        spec = comp["spec"]
        require(digest(spec) == link["spec"] and comp["state"] == "verified_locally"
                and spec["refs"]["candidate"] in release["manifest"]["pins"].values(), "stale_comparison")
        state = "pending"
        if event.get("healthy") is False or event.get("duplicates") or event.get("errors"):
            state = "regression"
        elif sample and sample["minimum_size"] >= spec["diagnostic"]["size"] and sample["eligible"] >= 100:
            if sample["reservation_errors"] or sample["queries"] != sample["eligible"]:
                state = "regression"
            elif event.get("healthy") and event.get("p95", float("inf")) < .8 * sample["baseline_p95"] and (
                    sample["completed"] + sample["declines"] == sample["eligible"] and sample["completed"] > 0):
                state = "confirmed"
            else:
                state = "investigate_latency_or_completion"
        confirmed &= state == "confirmed"
        regression |= state == "regression"
        key = digest([comp["id"], release["id"], event["event"]])
        c.put("replay_outcome", key, dict(ticket=spec["diagnostic"]["ticket"], bundle=comp["id"],
              release=release["id"], observation=digest([release["id"], event["event"]]), state=state))
        c.put("replay_status", comp["id"], dict(exposure=state, followup=key))
    return "regression" if regression else confirmed
