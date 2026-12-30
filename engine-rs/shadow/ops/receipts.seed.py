"""Ledger rows for receipts.jsonl: owner exports as a finished backup request leaves them, plus
damaged variants. No archive is written; backup.receipt reads the ledger only."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from fixture import context  # noqa: E402
from core import canonical, digest  # noqa: E402

c = context()
ARGS = {"recipient": "age1synthetic", "output": "/tmp/mw-shadow-ops/export.age"}
STAGED = dict(ARGS, scratch={"directory": "/tmp/mw-shadow-ops/scratch"})


def export(req, op, args, record_id, receipt, **reply):
    """Store a backup record under request `req` and the request's finished receipt."""
    c.request = req
    record = c.put("backup", record_id, receipt)
    response = dict(schema=1, request=req, target=op, ok=True, reason="ok", next=None, evidence=[],
                    revision=record["rev"], instance=c.instance, result=record)
    response.update(reply)
    c.db.execute("insert into requests values(?,?,?)",
                 (f"owner/owner/{req}", digest([op, args, c.instance, "owner"]), canonical(response)))
    return record


receipt = dict(output=ARGS["output"], bytes=4096, sha256="a" * 64, recipient=ARGS["recipient"],
               snapshot_audit={"count": 3, "head": "b" * 64})
export("bk-1", "backup", ARGS, "b-1", receipt)
export("bk-staged", "backup.staged", STAGED, "b-staged", dict(receipt, scratch={"plan": "c" * 64, "bytes": 10}))
export("bk-failed", "backup", ARGS, "b-failed", receipt, ok=False)
export("bk-other", "backup", ARGS, "b-other", receipt, request="bk-elsewhere")
export("bk-target", "backup", ARGS, "b-target", receipt, target="backup.staged")
export("bk-instance", "backup", ARGS, "b-instance", receipt, instance="another-instance")
export("bk-noresult", "backup", ARGS, "b-noresult", receipt, result=None)
export("bk-textid", "backup", ARGS, "b-textid", receipt, result={"id": 5})
# A record changed after its export, and a record written twice.
export("bk-changed", "backup", ARGS, "b-changed", receipt)
c.request = "later"
c.put("backup", "b-changed", dict(receipt, bytes=1))
export("bk-twice", "backup", ARGS, "b-twice", receipt)
c.db.execute("insert into events(kind,id,actor,at,data,prev,hash) values('backup','b-twice','owner',0,'{}','','')")
# An export whose event was written by someone else, and a reply that is not JSON.
export("bk-actor", "backup", ARGS, "b-actor", receipt)
c.db.execute("update events set actor='worker' where kind='backup' and id='b-actor'")
c.db.execute("insert into requests values(?,?,?)",
             ("owner/owner/bk-garbled", digest(["backup", ARGS, c.instance, "owner"]), "{not json"))
c.db.execute("insert into requests values(?,?,?)",
             ("owner/owner/bk-open", digest(["backup", ARGS, c.instance, "owner"]), None))
c.unlock()
c.close()
