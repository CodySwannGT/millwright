"""Record metric_events outcomes for the Rust port (issue #234).

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/gen_metric_events.py
Synthetic journals in memory: each case projects its last event through metric_events.facts with
the earlier events as history. Writes vectors/metric_events.json.
"""

import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "engine"))

import metric_events  # noqa: E402
import metric_store  # noqa: E402
from core import Error, canonical, digest  # noqa: E402

SCHEMA = """CREATE TABLE events(seq INTEGER PRIMARY KEY,kind TEXT,id TEXT,actor TEXT,
    at INTEGER,data TEXT,prev TEXT,hash TEXT);
    CREATE INDEX timeline ON events(kind,id,seq);"""


def project(events, projection):
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    proj = sqlite3.connect(":memory:", isolation_level=None)
    proj.row_factory = sqlite3.Row
    proj.executescript(metric_store.SCHEMA)
    for f in projection:
        metric_store.materialize(proj, "", "controller", f, 1, 1)
    for i, (kind, key, body, at) in enumerate(events):
        data = canonical(dict(schema=1, request="r", instance="i", body=body))
        db.execute(
            "insert into events(seq,kind,id,actor,at,data,prev,hash) values(?,?,?,?,?,?,?,?)",
            (i + 1, kind, key, "owner", at, data, "", ""),
        )
    row = db.execute("select * from events order by seq desc limit 1").fetchone()
    found = []
    try:
        for fact in metric_events.facts(SimpleNamespace(db=db, projection=proj), row):
            found.append(fact)
        return {"ok": found}
    except Error as e:
        return {"facts": found, "error": e.code}
    except Exception as e:  # noqa: BLE001
        return {"facts": found, "raised": type(e).__name__}


H = "ab" * 32
P = "demo"


def ev(kind, key, when, /, **body):
    return [kind, key, body, when]


def cases():
    out = []

    def case(name, events, projection=()):
        out.append(dict(name=name, events=events, projection=list(projection)))

    # system
    case("system first", [ev("system", "instance", 100, uuid="u", paused=False, slots=1, rev=1)])
    case("system pause", [
        ev("system", "instance", 100, paused=False, slots=1),
        ev("system", "instance", 200, paused=True, slots=1, pause_reason="maintenance"),
    ])
    case("system pause without reason", [
        ev("system", "instance", 100, paused=False, slots=1),
        ev("system", "instance", 200, paused=1, slots=2),
    ])
    case("system unpause", [
        ev("system", "instance", 100, paused=False, slots=1),
        ev("system", "instance", 200, paused=True, slots=1, pause_reason="incident"),
        ev("system", "instance", 250, paused=True, slots=3, pause_reason="incident"),
        ev("system", "instance", 300, paused=False, slots=3),
    ])
    case("system unpause unknown start", [
        ev("system", "instance", 200, paused=True, slots=1),
        ev("system", "instance", 300, paused=False, slots=1),
    ])
    case("system out of order clock", [
        ev("system", "instance", 100, paused=False, slots=1),
        ev("system", "instance", 400, paused=True, slots=1),
        ev("system", "instance", 300, paused=False, slots=1),
    ])
    case("system other id", [ev("system", "other", 100, paused=True, slots=4)])
    case("system deleted", [ev("system", "instance", 100, deleted=True)])
    case("system slots float", [ev("system", "instance", 100, slots=2.5, paused=None)])
    case("system slots bool", [ev("system", "instance", 100, slots=True)])
    case("system body list", [["system", "instance", [1, 2], 100]])
    # telemetry
    case("telemetry host", [ev("telemetry", "scheduler", 100, host={
        "host.free_bytes": 5, "host.load": 0.5, "host.peak_bytes": -1, "host.io_bytes": 2e18,
        "host.cpu_seconds": 12.25, "host.available_bytes": True})])
    case("telemetry other", [ev("telemetry", "probe", 100, host={"host.load": 1})])
    case("telemetry no host", [ev("telemetry", "scheduler", 100, host=[1])])
    # worker
    case("worker new", [ev("worker", "local", 100, enabled=True, slots=2, generation=1)])
    case("worker disabled", [
        ev("worker", "local", 100, enabled=True, slots=2, generation=1),
        ev("worker", "local", 200, enabled=False, slots=2, generation=1),
    ])
    case("worker same", [
        ev("worker", "local", 100, enabled=True, slots=2, generation=1, rev=1),
        ev("worker", "local", 200, enabled=True, slots=2, generation=1, rev=2),
    ])
    case("worker unsafe id", [ev("worker", "a..b", 100, enabled=True, slots=1, generation="g/1")])
    # tickets (economy._class labels every ticket fact)
    t = dict(project=P, id="t1", role="implementation", risk="high", state="submitted", created=50)
    case("ticket created", [ev("ticket", "t1", 100, **t)])
    case("ticket authorized and held", [
        ev("ticket", "t1", 100, **t),
        ev("ticket", "t1", 150, **dict(t, authorized=True, hold=True, risk="weird")),
    ])
    case("ticket hold released", [
        ev("ticket", "t1", 100, **t),
        ev("ticket", "t1", 150, **dict(t, hold=True)),
        ev("ticket", "t1", 170, **dict(t, hold=True, note="x")),
        ev("ticket", "t1", 200, **t),
    ])
    case("ticket started", [
        ev("ticket", "t1", 100, **t),
        ev("ticket", "t1", 120, **dict(t, authorized=True, state="ready")),
        ev("ticket", "t1", 200, **dict(t, authorized=True, state="running", tries=1, attempt="a1",
                                       frozen={"api_equivalent": 0.25})),
    ])
    case("ticket retry with checkpoint", [
        ev("ticket", "t1", 100, **dict(t, state="running", tries=1, attempt="a1")),
        ev("ticket", "t1", 200, **dict(t, state="ready", tries=1, checkpoint="c1")),
        ev("ticket", "t1", 300, **dict(t, state="running", tries=2, attempt="a2", checkpoint="c1")),
    ])
    case("ticket checkpoint handoff", [
        ev("ticket", "t1", 100, **dict(t, state="running", tries=1, attempt="a1")),
        ev("ticket", "t1", 200, **dict(t, state="ready", tries=1, attempt="a1", checkpoint="c1")),
    ])
    case("ticket cancelled", [
        ev("ticket", "t1", 100, **t),
        ev("ticket", "t1", 200, **dict(t, state="cancelled")),
    ])
    case("ticket tries text", [
        ev("ticket", "t1", 100, **dict(t, tries=None)),
        ev("ticket", "t1", 200, **dict(t, tries=1)),
    ])
    case("ticket missing state", [ev("ticket", "t1", 100, project=P, id="t1")])
    # verified deliveries and escapes
    release = dict(project=P, state="active", receipt="r" * 8,
                   manifest=dict(ticket="t1", run="v1", candidate="k1"))
    proof = dict(project=P, ticket="t1", passed=True, candidate="k1", state="passed")
    done = dict(t, state="completed", tries=1, release="rel1", updated=280)
    case("ticket completed verified", [
        ev("release", "rel1", 50, **release),
        ev("verification", "v1", 60, **proof),
        ev("ticket", "t1", 100, **dict(t, state="running", tries=1)),
        ev("ticket", "t1", 300, **done),
    ])
    escape_history = [
        ev("release", "rel1", 50, **release),
        ev("verification", "v1", 60, **proof),
        ev("ticket", "t1", 100, **dict(t, state="running", tries=1)),
        ev("ticket", "t1", 300, **done),
        ev("ticket", "t1", 320, **dict(done, hold=True)),
    ]
    case("incident escapes", escape_history + [ev("incident", "i1", 400, project=P, ticket="t1")])
    case("incident other project", escape_history + [ev("incident", "i1", 400, project="else", ticket="t1")])
    case("incident unknown ticket", [ev("incident", "i1", 400, project=P, ticket="nope")])
    case("incident without ticket", [ev("incident", "i1", 400, project=P)])
    case("incident list ticket", [ev("incident", "i1", 400, project=P, ticket=[1])])
    case("correction escapes", escape_history + [ev("correction", "t1", 400, project=P, report="fix")])
    case("correction editorial", escape_history + [ev("correction", "t1", 400, project=P)])
    case("incident proof mismatch", [
        ev("release", "rel1", 50, **release),
        ev("verification", "v1", 60, **dict(proof, candidate="other")),
        ev("ticket", "t1", 300, **done),
        ev("incident", "i1", 400, project=P, ticket="t1"),
    ])
    case("incident retired release reopened", [
        ev("release", "rel1", 50, **dict(release, state="retired")),
        ev("verification", "v1", 60, **proof),
        ev("ticket", "t1", 300, **done),
        ev("ticket", "t1", 350, **dict(done, state="ready")),
        ev("incident", "i1", 400, project=P, ticket="t1"),
    ])
    case("incident manifest list", [
        ev("release", "rel1", 50, **dict(release, manifest=[1])),
        ev("ticket", "t1", 300, **done),
        ev("incident", "i1", 400, project=P, ticket="t1"),
    ])
    # attempts and worker spans
    route = dict(project=P, profile="p1", profile_revision=3, role="implementation",
                 provider="openai", model="m-1", comparable=H)
    attempt = dict(id="a1", ticket="t1", worker="local", generation=2, route=route, rev=1)
    case("attempt started", [ev("attempt", "a1", 100, **attempt)])
    case("attempt revised", [ev("attempt", "a1", 100, **dict(attempt, rev=2))])
    case("attempt without project", [ev("attempt", "a1", 100, **dict(attempt, route={}))])
    case("attempt route list", [ev("attempt", "a1", 100, **dict(attempt, route=[1]))])
    case("attempt missing rev", [ev("attempt", "a1", 100, id="a1")])
    case("workspace", [
        ev("attempt", "a1", 100, **attempt),
        ev("workspace", "a1", 110, project=P, rev=1, prepare_seconds=4.5),
    ])
    case("workspace revised", [ev("workspace", "a1", 110, project=P, rev=2, prepare_seconds=4)])
    case("checkpoint restored", [
        ev("attempt", "a1", 100, **attempt),
        ev("checkpoint_restored", "a1", 120, project=P, seconds=7),
    ])
    case("worker span local", [
        ev("attempt", "a1", 100, **attempt),
        ev("worker_span", "a1", 130, project=P, replay=False, seconds=3.25, assignment_bytes=2048),
    ])
    case("worker span return", [
        ev("worker_span", "a1", 130, project=P, replay=1, seconds=-3, assignment_bytes=2e18),
    ])
    case("worker span missing bytes", [
        ev("worker_span", "a1", 130, project=P, replay=False, seconds=3),
    ])
    reservation = dict(project=P, status="settled", at=100, elapsed=40, slot_elapsed=45,
                       observed=dict(outcome="completed", effort="high", model="m-2"),
                       coverage="reported", forecast=dict(pricing={"m": [1, 2]}),
                       debit=dict(storage=1024, quota=2, compute=30.5), net_cash=0.5,
                       equivalent=1.25, usage=dict(input=10, output=20, read=0, write=None))
    case("reservation settled", [
        ev("attempt", "a1", 100, **attempt),
        ev("reservation", "a1", 200, **reservation),
    ])
    case("reservation unpriced", [ev("reservation", "a1", 200, **dict(reservation, unpriced=True))])
    case("reservation late", [ev("reservation", "a1", 120, **dict(reservation, at=100, elapsed=40))])
    case("reservation float elapsed", [ev("reservation", "a1", 200, **dict(reservation, elapsed=2.5))])
    case("reservation minimal", [ev("reservation", "a1", 200, project=P, status="settled")])
    case("reservation open", [ev("reservation", "a1", 200, project=P, status="held")])
    case("reservation bad clock", [ev("reservation", "a1", 200, **dict(reservation, at="x"))])
    case("reservation usage list", [ev("reservation", "a1", 200, **dict(reservation, usage=[1]))])
    # verification
    tests = [
        dict(rule="r1", state="passed", elapsed=2, controls=[
            dict(outcome="detected", hits=2), dict(outcome="detected", hits=0), dict(outcome="missed")]),
        dict(rule="r2", state="failed", cached=True),
        dict(rule="r3", state="passed", elapsed=1.5),
    ]
    case("verification", [
        ev("candidate", "k1", 50, attempt="a1", source_tree="f" * 40),
        ev("verification", "v1", 100, project=P, ticket="t1", candidate="k1", seconds=12,
           passed=True, state="passed", manifest=dict(policy="pol"), tests=tests),
    ])
    case("verification no candidate", [
        ev("verification", "v1", 100, project=P, ticket="t1", seconds=12, passed=0, state="failed"),
    ])
    case("verification passed none", [
        ev("verification", "v1", 100, project=P, ticket="t1", seconds=12, passed=None, state="failed"),
    ])
    case("verification passed float", [
        ev("verification", "v1", 100, project=P, ticket="t1", passed=0.9, state="failed"),
    ])
    case("verification bad hits", [
        ev("verification", "v1", 100, project=P, ticket="t1", passed=True, state="passed",
           tests=[dict(rule="r", state="passed", controls=[dict(outcome="detected", hits=None)])]),
    ])
    case("verification tests text", [
        ev("verification", "v1", 100, project=P, ticket="t1", passed=True, state="passed", tests="ab"),
    ])
    case("verification missing ticket", [ev("verification", "v1", 100, project=P, passed=True)])
    # question
    case("question answered", [
        ev("question", "q1", 100, project=P, state="pending"),
        ev("question", "q1", 150, project=P, state="pending", note="x"),
        ev("question", "q1", 300, project=P, state="answered", respondent_kind="human"),
    ])
    case("question answered twice", [
        ev("question", "q1", 300, project=P, state="answered"),
        ev("question", "q1", 400, project=P, state="answered"),
    ])
    case("question still pending", [ev("question", "q1", 100, project=P, state="pending")])
    # friction
    hist = [dict(episode=1, seconds=30, ended=130, category="held", outcome="ready"),
            dict(episode=2, seconds=5.5, ended=160, category="capacity", outcome="ready",
                 classification="necessary")]
    case("friction first", [ev("friction", "f1", 200, project=P, ticket="t1", history=hist)])
    case("friction changed", [
        ev("friction", "f1", 200, project=P, ticket="t1", history=hist[:1]),
        ev("friction", "f1", 300, project=P, ticket="t1",
           history=[hist[0], dict(hist[1], episode=2.0), dict(hist[1], episode=True, seconds=1)]),
    ])
    case("friction bad history", [ev("friction", "f1", 200, project=P, ticket="t1", history=[1])])
    case("friction list episode", [
        ev("friction", "f1", 200, project=P, ticket="t1", history=[dict(hist[0], episode=[1])]),
    ])
    # quality
    qrow = dict(case="c1", policy="pol", defects=["d1", "d2", "d3"], covered=["d1", "d2", "zz"],
                findings=["d1", "d2", "d3", "x"], review_seconds=60)
    other = dict(rule="r0", row=dict(qrow, defects=["d1", 1], covered=[]), project=P, rev=1, updated=90)
    case("quality case", [
        ev("quality_case", digest(["c1", "r0"]), 90, **other),
        ev("quality_case", digest(["c1", "r1"]), 100, project=P, rule="r1", covered_by="r0", rev=1,
           updated=100, row=qrow),
    ])
    case("quality case ungraded", [
        ev("quality_case", "q", 100, project=P, rule="r1", rev=1, updated=100,
           row=dict(case="c1", policy="pol", findings=[])),
    ])
    case("quality case revised", [
        ev("quality_case", digest(["c1", "r1"]), 100, project=P, rule="r1", rev=1, updated=100,
           row=dict(qrow, covered=[])),
        ev("quality_case", digest(["c1", "r2"]), 110, project=P, rule="r2", covered_by="r1", rev=1,
           updated=110, row=dict(qrow, defects=["d1", "d4"], covered=["d1", "d4", 1.0])),
        ev("quality_case", digest(["c1", "r1"]), 200, project=P, rule="r1", rev=2, updated=200,
           row=dict(qrow, defects=["d4", 1])),
    ], projection=[dict(project=P, metric="quality.uncovered", id="x1", at=150, amount=1,
                        tags=dict(case="c1", covered_by="r1", rule="r2", policy="pol"))])
    case("quality case revised spread", [
        ev("quality_case", digest(["c1", "r2"]), 110, project=P, rule="r2", rev=1, updated=110,
           row=dict(qrow, defects=["d1"], covered=["d1"])),
        ev("quality_case", digest(["c1", "r1"]), 200, project=P, rule="r1", rev=2, updated=200,
           row=qrow),
    ], projection=[dict(project=P, metric="quality.uncovered", id="x1", at=150, amount=1,
                        tags=dict(case="c1", covered_by="r1", rule="r2", key="k"))])
    case("quality case covered text", [
        ev("quality_case", "q", 100, project=P, rule="r1", covered_by="r0", rev=1, updated=100,
           row=dict(qrow, covered="d1")),
    ])
    case("quality case defects number", [
        ev("quality_case", "q", 100, project=P, rule="r1", rev=1, updated=100,
           row=dict(qrow, defects=3)),
    ])
    case("quality case covered unhashable", [
        ev("quality_case", "q", 100, project=P, rule="r1", rev=1, updated=100,
           row=dict(qrow, covered=[["d1"]])),
    ])
    case("quality scan", [
        ev("quality_scan", "s1", 100, project=P, candidate="k1", policy="pol",
           seconds={"lint": 2, "types": 3.5, "bad pack": -1}),
    ])
    case("quality scan list", [ev("quality_scan", "s1", 100, project=P, seconds=[1])])
    # guidance, evaluation, experiment
    case("guidance receipt", [
        ev("guidance_receipt", "g1", 100, project=P, ticket="t1", attempt="a1", lesson="l1",
           profile="p1", revision=4, bytes=900, acknowledged=True),
    ])
    case("guidance not acknowledged", [
        ev("guidance_receipt", "g1", 100, project=P, bytes=900, acknowledged=None),
    ])
    case("evaluation", [
        ev("evaluation", "e1", 100, project=P, ticket="t1", suite="s", seconds=33,
           result=dict(verdict="better")),
    ])
    case("evaluation result list", [ev("evaluation", "e1", 100, project=P, result=[1])])
    case("experiment", [
        ev("experiment", "x1", 100, project=P, state="draft"),
        ev("experiment", "x1", 200, project=P, state="running", ticket="t1"),
    ])
    case("experiment same", [
        ev("experiment", "x1", 100, project=P, state="running"),
        ev("experiment", "x1", 200, project=P, state="running"),
    ])
    # outcome evidence
    case("observed delivery", [
        ev("observed_delivery", "d1", 100, project=P, proof="1" * 64, producer="peerA",
           release="r1", verify=dict(tree="b" * 40), actor="agent", cause="rollback",
           state="delivered", recovery=False, human=None, at=90),
    ])
    case("observed decision", [
        ev("observed_decision", "d2", 100, project=P, proof="2" * 64, producer="peerB",
           study="s1", design="agent", case="a" * 64, truth="defective", baseline="block",
           candidate="allow", at=None),
    ])
    case("observed delivery missing", [ev("observed_delivery", "d1", 100, project=P)])
    # kinds outside the boundary
    case("unknown kind", [ev("profile", "p1", 100, project=P)])
    return out


def main():
    journals = []
    for c in cases():
        c["expect"] = project(c["events"], c["projection"])
        journals.append(c)
    tags = []
    for v in ["abc", "a" * 100, "a" * 101, "a..b", "-x", 5, -5, 2**63, True, 1.5, None, [1], {"a": 1},
              "é", "a b", ""]:
        try:
            tags.append([v, metric_events._tag(v)])
        except Exception as e:  # noqa: BLE001
            tags.append([v, {"raised": type(e).__name__}])
    out = dict(
        metrics=[[k, *v] for k, v in metric_events.METRICS.items()],
        kinds=sorted(metric_events.KINDS),
        tags=tags,
        journals=journals,
    )
    (HERE / "metric_events.json").write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
