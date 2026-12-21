"""Rebuildable observations. The controller journal owns all receipts and ordering."""

from contextlib import contextmanager, closing
from types import SimpleNamespace
import json
import re
import shutil
import sqlite3
import time

from core import canonical, digest, now, require
import outcome_evidence

PAGE = 500
DAY = 86400
DETAIL = 30 * DAY
SUMMARY = 90 * DAY
# Half of the 64 MiB allowance is reserved for the rollback journal.
SCHEMA = """
CREATE TABLE IF NOT EXISTS cursor(seq INTEGER PRIMARY KEY, head TEXT, definition TEXT, instance TEXT,
                                  cpu REAL, pages INTEGER, floor INTEGER);
CREATE TABLE IF NOT EXISTS facts (
  origin TEXT, ref TEXT, project TEXT, source TEXT, metric TEXT, id TEXT,
  at INTEGER, amount REAL, tags TEXT, revision INTEGER, hash TEXT, seq INTEGER,
  PRIMARY KEY(origin,ref)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS lookup ON facts(project,metric,at DESC);
CREATE INDEX IF NOT EXISTS expires ON facts(at);
CREATE INDEX IF NOT EXISTS coverage ON facts(project,json_extract(tags,'$.case'),json_extract(tags,'$.covered_by'))
    WHERE metric='quality.uncovered' AND origin='';
CREATE INDEX IF NOT EXISTS outbound ON facts(project,origin,seq);
CREATE TABLE IF NOT EXISTS daily (
  project TEXT, source TEXT, metric TEXT, day INTEGER, n INTEGER, total REAL, missing INTEGER,
  PRIMARY KEY(project,source,metric,day)
) WITHOUT ROWID;
"""


def reference(origin, source, f):
    # Provider-native identities are independent of who collected the data.
    shared = source in ("github-actions", "github-review")
    key = f["tags"].get("repository") if shared else origin
    if f["metric"] in outcome_evidence.METRICS:
        # A project work item or study case can be observed from more than one host.
        key = ""
    identity = provider_id(f["id"]) if shared else f["id"]
    return digest([f["project"], key, source, f["metric"], identity])


def provider_id(value):
    return value if re.fullmatch("[a-f0-9]{64}", value) else digest(value)


def materialize(db, origin, source, f, seq, revision):
    ref = reference(origin, source, f)
    stamp = digest({k: f[k] for k in ("metric", "id", "at", "amount", "tags")})
    # Expired detail can no longer identify a prior version in a daily
    # bucket. Suppress that bucket until replay rather than counting twice.
    if not origin:
        db.execute(
            """UPDATE daily SET n=-1 WHERE project=? AND source=? AND metric=? AND day=?""",
            (f["project"] or "", source, f["metric"], f["at"] // DAY),
        )
    db.execute(
        """INSERT INTO facts VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(origin,ref) DO UPDATE SET at=excluded.at,amount=excluded.amount,
                  tags=excluded.tags,revision=excluded.revision,hash=excluded.hash,seq=excluded.seq
                  WHERE excluded.revision>facts.revision""",
        (
            origin,
            ref,
            f["project"] or "",
            source,
            f["metric"],
            f["id"],
            f["at"],
            f["amount"],
            canonical(f["tags"]),
            revision,
            stamp,
            seq,
        ),
    )


def decode(r):
    d = dict(r)
    d["tags"] = json.loads(d["tags"])
    return d


def prune(db, at, floor=0):
    cutoff = max(at - DETAIL, floor)
    rows = db.execute(
        "SELECT origin,ref,project,source,metric,at,amount,json_extract(tags,'$.state') AS state FROM facts WHERE at<? LIMIT ?",
        (cutoff, PAGE),
    ).fetchall()
    for r in rows:
        if not r["origin"] and r["at"] >= at - SUMMARY and r["state"] not in ("withdrawn", "outside_cohort"):
            db.execute(
                """INSERT INTO daily VALUES(?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET
                          n=n+1,total=total+excluded.total,missing=missing+excluded.missing WHERE n>=0""",
                (
                    r["project"],
                    r["source"],
                    r["metric"],
                    r["at"] // DAY,
                    1,
                    r["amount"] or 0,
                    int(r["amount"] is None),
                ),
            )
        db.execute("DELETE FROM facts WHERE origin=? AND ref=?", (r["origin"], r["ref"]))
    db.execute("DELETE FROM daily WHERE day<?", ((at - SUMMARY) // DAY,))
    return len(rows)


def refresh(c, db, definition):
    import metric_events

    c = SimpleNamespace(db=c.db, instance=c.instance, read=getattr(c, "read", None), projection=db)
    # Read only committed input, even if an operation calls us before committing.
    last = db.execute("SELECT * FROM cursor").fetchone()
    pos = 0
    at = now()
    started = time.process_time()
    if last:
        head = c.db.execute("SELECT hash FROM events WHERE seq=?", (last["seq"],)).fetchone()
        if (
            last["definition"] == definition
            and last["instance"] == c.instance
            and ((head and head[0] == last["head"]) or not last["seq"])
        ):
            pos = last["seq"]
        else:
            db.execute("DELETE FROM facts")
            db.execute("DELETE FROM daily")
            last = None
    end = c.db.execute("SELECT coalesce(max(seq),0) FROM events").fetchone()[0]
    high = min(end, pos + PAGE)
    floor = max(at - DETAIL, last["floor"] if last else 0)
    # Keep headroom for a full next page. Under pressure, commit a bounded
    # compaction on its own so a failed write cannot roll back reclamation.
    limit = db.execute("PRAGMA max_page_count").fetchone()[0]
    used = db.execute("PRAGMA page_count").fetchone()[0] - db.execute("PRAGMA freelist_count").fetchone()[0]
    pressure = used * 4 >= limit * 3
    trimmed = 0
    if pressure:
        oldest = db.execute("SELECT at FROM facts ORDER BY at LIMIT ?", (PAGE,)).fetchall()
        if oldest:
            floor = max(floor, min(at, oldest[-1][0] + 1))
        trimmed = prune(db, at, floor)
        if trimmed:
            high = pos
    # A very large verification may itself span more than one page.
    db.execute("CREATE TABLE IF NOT EXISTS partial (seq INTEGER PRIMARY KEY, consumed INTEGER)")
    partial = db.execute("SELECT * FROM partial").fetchone() if last else None
    if not trimmed:
        db.execute("DELETE FROM partial")
    # Also bound history traversed when journal rows yield no facts.
    kinds = sorted(set(metric_events.KINDS) | {"metric_batch"})
    sql = "SELECT * FROM events NOT INDEXED WHERE seq>? AND seq<=? AND kind IN (SELECT value FROM json_each(?)) ORDER BY seq"
    projected = 0
    for event in c.db.execute(sql, (pos, high, canonical(kinds))).fetchall():
        seq = event["seq"]
        if projected >= PAGE or (projected and time.process_time() - started > 0.08):
            high = seq - 1
            break
        if event["kind"] == "metric_batch":
            info = json.loads(event["data"])["body"]
            if projected and projected + info["count"] > PAGE:
                high = seq - 1
                break
            for fact in json.loads(c.read(info["blob"])):
                if fact["at"] >= at - SUMMARY:
                    materialize(
                        db,
                        info["origin"],
                        fact.get("source", info["source"]),
                        fact,
                        seq,
                        fact.get("revision", 1),
                    )
                projected += 1
        else:
            for index, fact in enumerate(metric_events.facts(c, event)):
                if partial and seq == partial["seq"] and index < partial["consumed"]:
                    continue
                if projected >= PAGE:
                    db.execute("INSERT INTO partial VALUES(?,?)", (seq, index))
                    high = seq - 1
                    break
                if fact["at"] >= at - SUMMARY:
                    materialize(db, "", "controller", fact, seq, seq)
                projected += 1
            if high < seq:
                break
    # Finish a backfill before folding expired facts, so later revisions win.
    if not trimmed and high == end:
        trimmed = prune(db, at, floor)
    head = c.db.execute("SELECT hash FROM events WHERE seq=?", (high,)).fetchone()
    cpu, pages = (last["cpu"], last["pages"]) if last else (0.0, 0)
    if not last or pos != high or projected or trimmed:
        cpu += time.process_time() - started
        pages += 1
        db.execute("DELETE FROM cursor")
        db.execute(
            "INSERT INTO cursor VALUES(?,?,?,?,?,?,?)",
            (high, head[0] if head else "", definition, c.instance, cpu, pages, floor),
        )
    return dict(
        through=high,
        remaining=end - high,
        complete=high == end and trimmed < PAGE,
        projected=projected,
        pages=pages,
        cpu_seconds=round(cpu, 6),
        bytes=db.execute("PRAGMA page_size").fetchone()[0] * db.execute("PRAGMA page_count").fetchone()[0],
        detail_since=floor,
        truncated=floor > at - DETAIL,
    )


@contextmanager
def opened(c, definition):
    path = c.home / "observations.sqlite"
    require(not path.is_symlink() and shutil.disk_usage(c.home).free > 96 * 1024**2, "metrics_pressure")
    db = sqlite3.connect(path, timeout=0.1, isolation_level=None)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA page_size=4096")
        require(db.execute("PRAGMA page_size").fetchone()[0] == 4096, "metric_page_size")
        db.execute("PRAGMA max_page_count=7680")
        db.execute("PRAGMA temp_store=MEMORY")
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        with closing(
            sqlite3.connect(
                (c.home / "state.db").as_uri() + "?mode=ro", uri=True, timeout=0.1, isolation_level=None
            )
        ) as snapshot:
            snapshot.row_factory = sqlite3.Row
            snapshot.execute("BEGIN")
            progress = refresh(SimpleNamespace(db=snapshot, instance=c.instance, read=c.read), db, definition)
        db.commit()
        yield db, progress
    finally:
        db.close()
