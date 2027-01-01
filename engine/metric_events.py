"""Pure projections of committed observations. Never read current state to explain a past event."""

import json
import os
import re
import resource
import shutil
import sys
from pathlib import Path

from core import digest, now
import economy
import outcome_evidence

_HOST = {
    "host.free_bytes": ("bytes", "Available bytes on the controller volume"),
    "host.available_bytes": ("bytes", "Available host memory where reported by the OS"),
    "host.load": ("load", "One-minute OS load average"),
    "host.cpu_seconds": ("seconds", "Host busy CPU counter since boot, across all CPUs"),
    "host.io_bytes": ("bytes", "Host block input and output counter since boot"),
    "host.peak_bytes": ("bytes", "Peak RSS of the sampled scheduler command"),
}
_ADMIN = {
    "factory.pause": ("count", "Admission pauses started, by declared reason, including planned maintenance"),
    "factory.pause_seconds": ("seconds", "Closed admission pauses. No inference of idle worker time"),
    "factory.slots": ("slots", "Configured factory capacity on change"),
    "worker.slots": ("slots", "Configured enabled worker capacity on change, before qualification"),
}
INSTALLATION = frozenset(_ADMIN) | frozenset(_HOST)
METRICS = {
    **_ADMIN,
    **_HOST,
    **outcome_evidence.METRICS,
    "ticket.created": ("count", "Submitted tickets, including proposals"),
    "ticket.authorized": ("count", "Authorizations, including renewed authorization after revocation"),
    "ticket.started": ("count", "Distinct tickets reaching a first reservation"),
    "ticket.completed": ("count", "Tickets reaching completed state, including internal work"),
    "ticket.first_pass": ("fraction", "Among completed tickets, completed on first attempt"),
    "ticket.lead_seconds": ("seconds", "Submission to completion, including pre-authorization time"),
    "ticket.stage_seconds": ("seconds", "Time spent in each closed ticket stage, including external waits"),
    "ticket.hold": ("count", "Ticket hold flags set"),
    "ticket.hold_seconds": ("seconds", "Closed ticket holds. May overlap other waits"),
    "ticket.suspended": ("count", "Transitions into suspension"),
    "ticket.cancelled": ("count", "Cancelled tickets"),
    "ticket.rejected": ("count", "Rejected proposals"),
    "ticket.checkpoint": ("count", "Attempts handing off a saved workspace"),
    "ticket.resumed": ("count", "Attempts begun with a saved checkpoint, including failed restores"),
    "ticket.restore_seconds": ("seconds", "Confirmed checkpoint restore and revalidation runtime"),
    "queue.initial_seconds": ("seconds", "Submission to first reservation"),
    "queue.authorized_seconds": ("seconds", "Latest authorization to first reservation, including blockers"),
    "queue.block_seconds": ("seconds", "Observed scheduler block per category. Categories may overlap"),
    "attempt.started": ("count", "Execution leases opened"),
    "attempt.retry": ("count", "Attempts beyond the first, including resumptions"),
    "attempt.slot_seconds": ("seconds", "Reservation to settlement, including unsuccessful attempts"),
    "attempt.peak_bytes": ("bytes", "Settled peak workspace storage debit"),
    "worker.checkout_seconds": ("seconds", "Successful workspace preparation, before checkpoint restoration"),
    "worker.launch_seconds": ("seconds", "Client exchange and response processing, including failures"),
    "worker.assignment_bytes": ("bytes", "Serialized assignment supplied to the worker, excluding output"),
    "cost.cash_usd": ("USD", "Confirmed net cash on an attempt, excluding estimates and reservations"),
    "cost.equivalent_usd": ("USD", "Fully priced API equivalent, separate from actual cash"),
    "cost.forecast_usd": ("USD", "API equivalent forecast frozen at first reservation"),
    "usage.quota": ("units", "Settled units of allowance"),
    "usage.compute_seconds": (
        "seconds",
        "Settled compute debit, defaulting to elapsed time without a compute report",
    ),
    "usage.input_tokens": ("tokens", "Reported uncached input tokens"),
    "usage.output_tokens": ("tokens", "Reported output tokens"),
    "usage.read_tokens": ("tokens", "Reported cached reads"),
    "usage.write_tokens": ("tokens", "Reported cached writes"),
    "verification.seconds": (
        "seconds",
        "Protected verification runtime, including failed and unavailable runs",
    ),
    "verification.passed": ("fraction", "Successful protected verification runs"),
    "check.seconds": ("seconds", "Elapsed per executed check. Cached checks excluded"),
    "check.passed": ("fraction", "Independent check passes. Cached checks excluded"),
    "check.cached": ("fraction", "Reused check results"),
    "control.detected": ("fraction", "Seeded controls caught with at least one hit"),
    "quality.defects": ("count", "Confirmed defects per graded rule and case"),
    "quality.uncovered": ("count", "Confirmed defects lacking another protected rule per case"),
    "quality.false_positives": ("count", "Graded findings without a confirmed defect"),
    "quality.review_seconds": ("seconds", "Reported review effort per case and rule"),
    "quality.pack_seconds": ("seconds", "Measured pack execution time, counted once per scan and pack"),
    "intervention.answer": ("count", "Decision answers by self-declared respondent class"),
    "intervention.wait_seconds": ("seconds", "Wall time from pending decision to recorded answer"),
    "delivery.verified": (
        "count",
        "Completed ticket with matching proof and release receipt, net of escapes",
    ),
    "delivery.escape": ("count", "Tickets with a linked incident or confirmed follow-up correction"),
    "incident.opened": ("count", "Recorded incidents"),
    "guidance.bytes": ("bytes", "Optional instructions delivered to a client"),
    "guidance.acknowledged": ("fraction", "Delivery acknowledgements for optional guidance"),
    "learning.trial": ("count", "Completed controller evaluations, by verdict"),
    "learning.seconds": ("seconds", "Elapsed controller evaluation time"),
    "learning.experiment": ("count", "Experiment transitions, by resulting state"),
}
KINDS = frozenset(
    (
        "system",
        "telemetry",
        *outcome_evidence.KINDS.values(),
        "worker",
        "ticket",
        "attempt",
        "workspace",
        "worker_span",
        "reservation",
        "checkpoint_restored",
        "verification",
        "question",
        "friction",
        "quality_case",
        "quality_scan",
        "guidance_receipt",
        "experiment",
        "evaluation",
        "correction",
        "incident",
    )
)
_SAFE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def host_sample(home):
    """One local sample per interval. Unavailable OS counters stay missing."""
    sample = {}
    try:
        sample["host.free_bytes"] = shutil.disk_usage(home).free
        sample["host.load"] = os.getloadavg()[0]
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        sample["host.peak_bytes"] = rss if sys.platform == "darwin" else rss * 1024
        if sys.platform == "linux":
            with Path("/proc/stat").open() as f:
                counters = [int(n) for n in f.readline().split()[1:9]]
            sample["host.cpu_seconds"] = (sum(counters[:3]) + sum(counters[5:])) / os.sysconf("SC_CLK_TCK")
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemAvailable:"):
                    sample["host.available_bytes"] = int(line.split()[1]) * 1024
            io = dict(line.split() for line in Path("/proc/vmstat").read_text().splitlines())
            sample["host.io_bytes"] = (int(io["pgpgin"]) + int(io["pgpgout"])) * 1024
    except (OSError, IndexError, ValueError, KeyError, ZeroDivisionError):
        pass
    return sample


def idle_seconds():
    """Idle time of all processors since the start of the system. None where it cannot be read. On Linux the wait for a
    disk does not count: more work would wait there too. A Mac counts it as idle and does not say how much it was."""
    try:
        if sys.platform == "darwin":
            import ctypes

            system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            system.mach_host_self.restype = ctypes.c_uint
            ticks, size = (ctypes.c_uint * 4)(), ctypes.c_uint(4)  # user, system, idle, nice
            host = system.mach_host_self()  # Each call adds a reference that somebody has to give back.
            try:
                failed = system.host_statistics(host, 3, ctypes.byref(ticks), ctypes.byref(size))
            finally:
                system.mach_port_deallocate(ctypes.c_uint.in_dll(system, "mach_task_self_"), host)
            return None if failed else ticks[2] / os.sysconf("SC_CLK_TCK")
        with Path("/proc/stat").open() as f:
            return int(f.readline().split()[4]) / os.sysconf("SC_CLK_TCK")
    except (OSError, AttributeError, IndexError, ValueError):
        return None


def free_cores(c, host):
    """Processors that were idle over the last minute or so. Where that is not known, what the load leaves. The load also
    counts work that waits, so it makes a machine look busier than it is."""
    cores, idle, at = os.cpu_count() or 1, idle_seconds(), now()
    for then, before in c.get("telemetry", "scheduler", {}).get("idle", []):
        if idle is not None and 20 <= at - then <= 180 and idle >= before:
            return min(cores, (idle - before) / (at - then))
    return cores - host.get("host.load", 0)


def _tag(value):
    # Only explicitly selected IDs or controlled categories reach this helper.
    if type(value) in (str, int) and _SAFE.fullmatch(str(value)) and ".." not in str(value):
        return str(value)
    return digest(value)


def _elapsed(start, end):
    return end - start if type(start) is int and 0 <= start <= end else None


class _Event:
    def __init__(self, c, row):
        self.db = c.db
        self.projection = getattr(c, "projection", None)
        self.kind, self.id = row["kind"], row["id"]
        self.seq, self.at = row["seq"], row["at"]
        self.body = json.loads(row["data"])["body"]
        self.project = self.body.get("project")

    def find(self, kind, key, *, first=False):
        # All supporting reads use the (kind, id, seq) timeline index as of the source event.
        order = "asc" if first else "desc"
        row = self.db.execute(
            "select data from events where kind=? and id=? and seq<? order by seq " + order + " limit 1",
            (kind, key, self.seq),
        ).fetchone()
        return json.loads(row[0])["body"] if row else {}

    def since(self, field, value, *, kind=None, key=None):
        # Find the beginning of the previous continuous stage, even if other fields changed.
        # A long run of edits is left unmeasured rather than truncating a duration.
        rows = self.db.execute(
            "select at,json_extract(data,?) from events where kind=? and id=? "
            "and seq<? order by seq desc limit 33",
            ("$.body." + field, kind or self.kind, key or self.id, self.seq),
        )
        start = None
        for i, (at, prior) in enumerate(rows):
            if prior != value:
                break
            if i == 32 or at > (start if start is not None else self.at):
                return None
            start = at
        return _elapsed(start, self.at)

    def fact(self, metric, amount=1, *, at=None, key=None, **tags):
        if type(amount) not in (float, int) or not 0 <= amount <= 1e18:
            amount = None
        return dict(
            project=self.project,
            metric=metric,
            id=digest([metric, self.id if key is None else key]),
            at=self.at if at is None else at,
            amount=amount,
            tags={k: _tag(v) for k, v in tags.items() if v is not None},
        )

    def system(self):
        if self.id != "instance":
            return
        prior = self.find(self.kind, self.id)
        if self.body.get("slots") != prior.get("slots"):
            yield self.fact("factory.slots", self.body.get("slots"), key=self.seq)
        if bool(self.body.get("paused")) != bool(prior.get("paused")):
            if self.body["paused"]:
                yield self.fact(
                    "factory.pause", key=self.seq, reason=self.body.get("pause_reason", "unknown")
                )
            else:
                yield self.fact(
                    "factory.pause_seconds",
                    self.since("paused", True),
                    key=self.seq,
                    reason=prior.get("pause_reason", "unknown"),
                )

    def telemetry(self):
        if self.id == "scheduler" and isinstance(self.body.get("host"), dict):
            for name in _HOST:
                yield self.fact(name, self.body["host"].get(name), key=self.seq)

    def worker(self):
        prior = self.find(self.kind, self.id)
        if any(prior.get(k) != self.body.get(k) for k in ("generation", "slots", "enabled")):
            amount = self.body.get("slots") if self.body.get("enabled") else 0
            yield self.fact(
                "worker.slots", amount, worker=self.id, generation=self.body.get("generation"), key=self.seq
            )

    def ticket(self):
        t = self.body
        old = self.find("ticket", self.id)
        risk = t.get("risk")
        labels = dict(
            ticket=self.id,
            role=t.get("role"),
            cohort=economy._class(t),
            risk=risk if risk in ("routine", "high", "critical", "low", "medium") else "other",
        )
        if not old:
            yield self.fact("ticket.created", **labels)
        if t.get("authorized") and not old.get("authorized"):
            yield self.fact("ticket.authorized", key=self.seq, **labels)
        if t.get("hold") and not old.get("hold"):
            yield self.fact("ticket.hold", key=self.seq, **labels)
        elif old.get("hold") and not t.get("hold"):
            yield self.fact("ticket.hold_seconds", self.since("hold", True), key=self.seq, **labels)
        if old.get("attempt") and t.get("checkpoint") and t["checkpoint"] != old.get("checkpoint"):
            yield self.fact("ticket.checkpoint", key=old["attempt"], attempt=old["attempt"], **labels)
        if t.get("tries", 0) > old.get("tries", 0):
            attempt = t.get("attempt")
            if t["tries"] == 1:
                yield self.fact("ticket.started", attempt=attempt, **labels)
                yield self.fact("queue.initial_seconds", _elapsed(t.get("created"), self.at), **labels)
                yield self.fact("queue.authorized_seconds", self.since("authorized", True), **labels)
                yield self.fact("cost.forecast_usd", (t.get("frozen") or {}).get("api_equivalent"), **labels)
            else:
                yield self.fact("attempt.retry", key=attempt, attempt=attempt, **labels)
            if t.get("checkpoint"):
                yield self.fact("ticket.resumed", key=attempt, attempt=attempt, **labels)
        state = t["state"]
        if state == old.get("state"):
            return
        if old:
            yield self.fact(
                "ticket.stage_seconds",
                self.since("state", old["state"]),
                key=self.seq,
                stage=old["state"],
                outcome=state,
                attempt=old.get("attempt"),
                **labels,
            )
        if state in ("cancelled", "rejected", "suspended"):
            yield self.fact("ticket." + state, key=self.seq, **labels)
        if old.get("state") == "completed" and old.get("release"):
            yield from self.verified(old, escaped=True)
        if state == "completed":
            yield self.fact("ticket.completed", **labels)
            yield self.fact("ticket.lead_seconds", _elapsed(t.get("created"), self.at), **labels)
            if t.get("tries"):
                yield self.fact("ticket.first_pass", int(t["tries"] - t.get("spared", 0) == 1), **labels)
            if t.get("release"):
                yield from self.verified(t)

    def verified(self, t, *, escaped=False):
        release = self.find("release", t.get("release"))
        m = release.get("manifest", {})
        proof = self.find("verification", m.get("run"))
        if (
            release.get("state") in ("active", "retired")
            and release.get("receipt")
            and t.get("state") == "completed"
            and t["id"] == m.get("ticket") == proof.get("ticket")
            and self.project == release.get("project") == proof.get("project")
            and proof.get("passed")
            and m.get("candidate")
            and m["candidate"] == proof.get("candidate")
        ):
            # Later hold edits may update the ticket without changing its completion time.
            age = self.since("state", "completed", kind="ticket", key=t["id"]) if escaped else 0
            yield self.fact(
                "delivery.verified",
                int(not escaped),
                key=t["id"],
                at=self.at - age if age is not None else t["updated"],
                ticket=t["id"],
                run=m["run"],
                release=t["release"],
            )

    def incident(self):
        t = self.find("ticket", self.body.get("ticket"))
        yield self.fact("incident.opened", ticket=self.body.get("ticket"))
        if t and t.get("project") == self.project:
            yield from self.escape(t)

    def correction(self):
        # Release note amendments are editorial. Only a correction linked to a ticket is an escape.
        if self.body.get("report"):
            t = self.find("ticket", self.id)
            if t and t.get("project") == self.project:
                yield from self.escape(t)

    def escape(self, t):
        yield self.fact("delivery.escape", key=t["id"], ticket=t["id"], reason=self.kind)
        yield from self.verified(t, escaped=True)

    def friction(self):
        b = self.body
        prior = self.find("friction", self.id)
        previous = {x["episode"]: x for x in prior.get("history", [])}
        for item in b["history"]:
            if previous.get(item["episode"]) != item:
                yield self.fact(
                    "queue.block_seconds",
                    item["seconds"],
                    key=[self.id, item["episode"]],
                    at=item["ended"],
                    ticket=b["ticket"],
                    reason=item["category"],
                    outcome=item["outcome"],
                    classification=item.get("classification"),
                )

    def question(self):
        if self.body.get("state") == "answered" and self.find("question", self.id).get("state") != "answered":
            tags = dict(respondent=self.body.get("respondent_kind", "unknown"))
            yield self.fact("intervention.answer", **tags)
            yield self.fact("intervention.wait_seconds", self.since("state", "pending"), **tags)

    def worker_tags(self, x):
        route = x.get("route", {})
        return dict(
            attempt=x.get("id"),
            ticket=x.get("ticket"),
            worker=x.get("worker"),
            generation=x.get("generation"),
            profile=route.get("profile"),
            revision=route.get("profile_revision"),
            role=route.get("role"),
            provider=route.get("provider"),
            model=route.get("model"),
            cohort=route.get("comparable"),
        )

    def attempt(self):
        x = self.body
        if x["rev"] == 1:
            self.project = x.get("route", {}).get("project")
            yield self.fact("attempt.started", **self.worker_tags(x))

    def workspace(self):
        if self.body["rev"] == 1:
            labels = self.worker_tags(self.find("attempt", self.id))
            yield self.fact("worker.checkout_seconds", self.body.get("prepare_seconds"), **labels)

    def checkpoint_restored(self):
        labels = self.worker_tags(self.find("attempt", self.id))
        yield self.fact("ticket.restore_seconds", self.body.get("seconds"), **labels)

    def worker_span(self):
        labels = self.worker_tags(self.find("attempt", self.id))
        labels["kind"] = "return" if self.body["replay"] else "local"
        yield self.fact("worker.launch_seconds", self.body["seconds"], **labels)
        yield self.fact("worker.assignment_bytes", self.body["assignment_bytes"], **labels)

    def reservation(self):
        r = self.body
        if r["status"] != "settled":
            return
        labels = self.worker_tags(self.find("attempt", self.id))
        observed = r.get("observed", {})
        labels.update(
            outcome=observed.get("outcome"),
            coverage=r.get("coverage"),
            price=digest(r.get("forecast", {}).get("pricing")),
            effort=observed.get("effort"),
            model=observed.get("model"),
        )
        # Late usage and credits revise this attempt. Never count the reservation as a second settlement.
        at = r.get("at", self.at) + r.get("elapsed", 0)
        elapsed = r.get("elapsed") if 0 < at <= self.at else None
        if elapsed is None:
            at = self.at
        known = r.get("coverage") == "reported" and not r.get("unpriced")
        debit = r.get("debit", {})
        values = {
            "attempt.slot_seconds": r.get("slot_elapsed", elapsed),
            "attempt.peak_bytes": debit.get("storage"),
            "cost.cash_usd": r.get("net_cash"),
            "cost.equivalent_usd": r.get("equivalent") if known else None,
            "usage.quota": debit.get("quota"),
            "usage.compute_seconds": debit.get("compute"),
        }
        for kind in ("input", "output", "read", "write"):
            values["usage." + kind + "_tokens"] = r.get("usage", {}).get(kind)
        for name, amount in values.items():
            yield self.fact(name, amount, at=at, **labels)

    def verification(self):
        b = self.body
        candidate = self.find("candidate", b.get("candidate"))
        tags = dict(
            ticket=b["ticket"],
            candidate=b.get("candidate"),
            attempt=candidate.get("attempt"),
            tree=candidate.get("source_tree"),
            run=self.id,
            policy=b.get("manifest", {}).get("policy"),
        )
        yield self.fact("verification.seconds", b.get("seconds"), outcome=b["state"], **tags)
        yield self.fact("verification.passed", int(b["passed"]), outcome=b["state"], **tags)
        for i, check in enumerate(b.get("tests", [])):
            part = dict(rule=check.get("rule"), outcome=check.get("state"), **tags)
            cached = bool(check.get("cached"))
            yield self.fact("check.cached", int(cached), key=[self.id, i], **part)
            if cached:
                continue
            yield self.fact("check.seconds", check.get("elapsed"), key=[self.id, i], **part)
            yield self.fact("check.passed", int(check.get("state") == "passed"), key=[self.id, i], **part)
            for j, control in enumerate(check.get("controls", [])):
                detected = control.get("outcome") == "detected" and control.get("hits", 0) > 0
                yield self.fact("control.detected", int(detected), key=[self.id, i, j], **part)

    def quality_scan(self):
        for pack, seconds in self.body["seconds"].items():
            yield self.fact(
                "quality.pack_seconds",
                seconds,
                key=[self.id, pack],
                suite=pack,
                candidate=self.body.get("candidate"),
                policy=self.body.get("policy"),
            )

    def quality_case(self):
        row = self.body["row"]
        observed = self.find(self.kind, self.id, first=True) or self.body
        tags = dict(rule=self.body["rule"], case=row["case"], policy=row["policy"], at=observed["updated"])
        defects = row.get("defects")
        graded = defects is not None
        yield self.fact("quality.defects", len(defects) if graded else None, **tags)
        covered_by = self.body.get("covered_by")
        covered = set(row.get("covered", []))
        if covered:
            other = self.find(self.kind, digest([row["case"], covered_by]))
            covered.intersection_update(other.get("row", {}).get("defects") or [])
        yield self.fact(
            "quality.uncovered",
            len(defects) - len(covered) if graded else None,
            covered_by=covered_by,
            **tags,
        )
        # A corrected protected review also changes the unique catches of
        # other rules on this case. Supersede only those dependent receipts.
        if self.projection is not None and self.body.get("rev", 1) > 1:
            related = self.projection.execute(
                """SELECT tags,at FROM facts WHERE origin='' AND
                project=? AND metric='quality.uncovered' AND json_extract(tags,'$.case')=?
                AND json_extract(tags,'$.covered_by')=?""",
                (self.project, _tag(row["case"]), _tag(self.body["rule"])),
            ).fetchall()
            for known in related:
                labels = json.loads(known["tags"])
                key = digest([row["case"], labels["rule"]])
                prior = self.find(self.kind, key).get("row", {})
                if prior.get("defects") is not None:
                    overlap = set(prior.get("covered", [])).intersection(defects or [])
                    yield self.fact(
                        "quality.uncovered",
                        len(prior["defects"]) - len(overlap),
                        key=key,
                        at=known["at"],
                        **labels,
                    )
        yield self.fact(
            "quality.false_positives", len(row["findings"]) - len(defects) if graded else None, **tags
        )
        yield self.fact("quality.review_seconds", row.get("review_seconds"), **tags)

    def guidance_receipt(self):
        tags = {k: self.body.get(k) for k in ("ticket", "attempt", "lesson", "profile", "revision")}
        yield self.fact("guidance.bytes", self.body["bytes"], **tags)
        yield self.fact("guidance.acknowledged", int(self.body["acknowledged"]), **tags)

    def evaluation(self):
        b = self.body
        tags = dict(ticket=b.get("ticket"), suite=b.get("suite"), outcome=b["result"]["verdict"])
        yield self.fact("learning.trial", **tags)
        yield self.fact("learning.seconds", b.get("seconds"), **tags)

    def experiment(self):
        b = self.body
        if b["state"] != self.find("experiment", self.id).get("state"):
            yield self.fact(
                "learning.experiment",
                key=self.seq,
                ticket=b.get("ticket"),
                experiment=self.id,
                outcome=b["state"],
            )


def facts(c, event):
    """Only whitelisted fields on known controller events cross the measurement boundary."""
    if event["kind"] not in KINDS:
        return
    row = _Event(c, event)
    if row.body.get("deleted"):
        return
    projected = outcome_evidence.facts(row) if row.kind in outcome_evidence.KINDS.values() else getattr(row, row.kind)()
    for fact in projected:
        if fact["project"] or fact["metric"] in INSTALLATION:
            yield fact
