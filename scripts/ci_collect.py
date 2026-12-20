"""Collect job timing metadata for every observed GitHub Actions attempt. Preview by default."""

from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import urlencode

here = Path(__file__).resolve().parent
sys.path[:0] = [str(here), str(here.parent / "engine")]
from ci_baseline import Parser
from ci_outcomes import rpc
from ci_token import READ, protected
from core import Error
from factory_common import (
    ID,
    Invalid,
    directory,
    encode,
    lock,
    private,
    read,
    require,
    run,
    save,
    sha,
    unique,
    valid,
)
import metric_ci

DAY = 86400
DAILY_LIMIT = 150
SOURCE = "github-actions"


def token(a):
    if a.app_stdin:
        grant = json.loads(sys.stdin.buffer.read(16385), object_pairs_hook=unique)
        require(
            grant["repository_id"] == a.repository_id
            and grant["repository"] == a.repository
            and grant["permissions"] == READ
            and time.time() + 5 < grant["expires"] <= time.time() + 3660,
            "ci_token_scope",
        )
        secret = grant["token"]
    else:
        secret = (
            run(
                ["gh", "auth", "token", "--hostname", "github.com"],
                "github_auth_unavailable",
                timeout=10,
                stdin=subprocess.DEVNULL,
                env=dict(os.environ, GH_PROMPT_DISABLED="1", GH_DEBUG=""),
            )
            .decode()
            .strip()
        )
    require(isinstance(secret, str) and re.fullmatch("[!-~]{1,8192}", secret), "ci_token_invalid")
    return secret


class Throttled(Invalid):
    def __init__(self, response):
        at = int(time.time())
        after = response.getheader("Retry-After", "")
        reset = response.getheader("X-RateLimit-Reset", "")
        self.retry = max(
            at + 60, at + int(after) if after.isdigit() else 0, int(reset) if reset.isdigit() else 0
        )
        super().__init__("ci_rate_limited")


class Reader:
    """Only the Actions metadata reader sees this short-lived credential."""

    def __init__(self, a):
        self.prefix = "/repos/" + a.repository
        self.auth = token(a)

    def __call__(self, suffix, etag):
        conn = http.client.HTTPSConnection("api.github.com", timeout=15)
        headers = {
            "User-Agent": "Millwright-CI",
            "Authorization": "Bearer " + self.auth,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2026-03-10",
        }
        if etag:
            headers["If-None-Match"] = etag
        try:
            conn.request("GET", self.prefix + suffix, headers=headers)
            with conn.getresponse() as response:
                if response.status == 304 and etag:
                    return None, etag
                if response.status in (403, 429):
                    raise Throttled(response)
                require(response.status == 200, "ci_metadata_unavailable")
                raw = response.read((8 << 20) + 1)
                require(len(raw) <= 8 << 20, "ci_metadata_oversize")
                value = response.getheader("etag")
                return json.loads(raw, object_pairs_hook=unique), value if valid(
                    r"[!-~]{1,128}", value
                ) else None
        finally:
            conn.close()


def timestamp(at):
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_identity(a, repo):
    require(
        repo["id"] == a.repository_id
        and repo["full_name"].lower() == a.repository.lower()
        and not repo.get("disabled")
        and not repo.get("archived"),
        "ci_repository_changed",
    )


def runs(a, cursor, scan, get):
    lo, hi, page, expected = scan["ranges"].pop()
    suffix = "/actions/runs?" + urlencode(
        dict(
            created=timestamp(lo) + ".." + timestamp(hi),
            exclude_pull_requests="true",
            per_page=100,
            page=page,
        )
    )
    cached = cursor.get("unchanged") or {}
    etag = cached.get("etag") if cached.get("suffix") == suffix else None
    data, tag = get(suffix, etag)
    if data is None:
        require(etag and page == 1 and not scan["ranges"], "unexpected_not_modified")
        scan.update(unchanged=cached, known=cursor["known"], cached=len(cursor["known"]))
        return
    total, rows = data["total_count"], data["workflow_runs"]
    require(type(total) is int and total >= 0, "ci_run_count")
    # GitHub caps filtered searches at 1000. Split by time before claiming coverage.
    if total > 100 and hi > scan["at"]:
        # Avoid shifting offsets when new runs appear between page requests.
        scan["ranges"].append([lo, scan["at"], 1, None])
        return
    if total >= 1000:
        require(lo < hi and page == 1, "ci_window_too_dense")
        mid = (lo + hi) // 2
        scan["ranges"].extend([[lo, mid, 1, None], [mid + 1, hi, 1, None]])
        return
    require(expected in (None, total) and len(rows) == min(100, total - 100 * (page - 1)), "ci_page_changed")
    if page * 100 < total:
        scan["ranges"].append([lo, hi, page + 1, total])
    elif page == 1 and tag and not scan["ranges"] and not scan["seen"]:
        scan["unchanged"] = dict(suffix=suffix, etag=tag)
    for item in rows:
        check_identity(a, item["repository"])
        rid, attempt = metric_ci.number(item["id"]), int(metric_ci.number(item["run_attempt"]))
        created = metric_ci.stamp(item["created_at"])
        require(created and lo <= created <= hi and rid not in scan["seen"], "ci_page_changed")
        scan["seen"][rid] = True
        require(
            item["status"] in {"completed", "requested", "pending", "queued", "waiting", "in_progress"},
            "ci_run_status",
        )
        complete = item["status"] == "completed"
        if not complete:
            scan["open"] += 1
        last = attempt if complete else attempt - 1
        prior = cursor["known"].get(rid, 0)
        require(prior <= attempt, "ci_attempt_regressed")
        if last <= prior:
            scan["cached"] += prior
            scan["known"][rid] = prior
            continue
        scan["pending"].append(
            dict(
                run=int(rid),
                workflow=int(metric_ci.number(item["workflow_id"])),
                head=metric_ci.head(item["head_sha"]),
                attempt=prior + 1,
                last=last,
                page=1,
                total=None,
                jobs=[],
            )
        )


def next_attempt(a, scan, get):
    item = scan["pending"][0]
    rid, attempt, page = item["run"], item["attempt"], item["page"]
    data, _ = get(f"/actions/runs/{rid}/attempts/{attempt}/jobs?per_page=100&page={page}", None)
    rows, total = data["jobs"], data["total_count"]
    require(
        type(total) is int
        and total >= 0
        and item["total"] in (None, total)
        and len(rows) == min(100, total - 100 * (page - 1)),
        "ci_job_page_changed",
    )
    item["total"] = total
    for row in rows:
        require(row.get("run_id") == rid, "ci_job_scope")
        item["jobs"].append(metric_ci.minimize(row, rid, attempt, item["head"]))
    if len(item["jobs"]) < total:
        item["page"] += 1
        return []
    # GitHub can finish a run without creating jobs. Keep coverage incomplete,
    # revisit it next time and still collect later attempts in this window.
    events = (
        list(
            metric_ci.attempt_facts(
                a.project, a.repository_id, rid, attempt, item["head"], item["jobs"], item["workflow"]
            )
        )
        if total
        else []
    )
    missing = sum(f["amount"] is None for f in events) if events else 1
    scan["missing"] += missing
    scan["attempts"] += 1
    if missing:
        item.setdefault("incomplete", attempt)
    scan["known"][str(rid)] = item["incomplete"] - 1 if "incomplete" in item else attempt
    if attempt == item["last"]:
        scan["pending"].pop(0)
    else:
        item.update(attempt=attempt + 1, page=1, total=None, jobs=[])
    return events


def publish(a, state, target, events, complete):
    chunks = [events[i : i + 480] for i in range(0, len(events), 480)] or [[]]
    for index, chunk in enumerate(chunks):
        data = dict(
            project=a.project, source=SOURCE, events=chunk, complete=complete and index == len(chunks) - 1
        )
        if a.record:
            try:
                rpc("metrics.record", target=target, feed="ci-" + str(a.repository_id), **data)
            except Invalid as error:
                if str(error) != "metrics_catching_up":
                    raise
                rpc("metrics.scan", target=target)
                rpc("metrics.record", target=target, feed="ci-" + str(a.repository_id), **data)
        elif a.outbox:
            from metric_exchange import sign_key, verify

            seq = state["sequence"] + 1
            dest = a.outbox / f"{a.producer}-{seq:020}.json"
            payload = dict(
                data,
                schema=1,
                producer=a.producer,
                repository_id=a.repository_id,
                sequence=seq,
                at=int(time.time()),
            )
            if dest.exists():
                # Replay after an interrupted cursor update. Don't replace unacknowledged files.
                prior = read(dest)
                verify(target, prior)
                require(dict(prior["payload"], at=payload["at"]) == payload, "ci_sequence_conflict")
            else:
                require(
                    not dest.is_symlink()
                    and sum(p.stat().st_size for p in a.outbox.glob("*.json")) < 32 << 20,
                    "ci_outbox_full",
                )
                save(dest, sign_key(a.sign_key, payload))
            state["sequence"] = seq


def destination(a):
    require(
        valid(ID, a.project)
        and valid(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}", a.repository)
        and not a.repository.lower().endswith((".", ".git"))
        and 0 < a.repository_id < 2**63
        and 1 <= a.days <= 29
        and 1 <= a.requests <= DAILY_LIMIT,
        "invalid_ci_scope_or_limit",
    )
    if a.outbox:
        require(
            a.sign_key
            and valid(ID, a.producer)
            and a.outbox.is_absolute()
            and a.outbox.resolve() == a.outbox
            and not a.record,
            "ci_outbox_scope",
        )
        protected(a.sign_key)
        private(a.outbox)
        public = run(
            ["openssl", "pkey", "-in", a.sign_key, "-passin", "pass:", "-pubout"], "ci_signer"
        ).decode()
        require(
            re.fullmatch(
                r"-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA[A-Za-z0-9+/]{43}=\n"
                r"-----END PUBLIC KEY-----\n?",
                public,
            ),
            "ci_signer",
        )
        return public
    require(not a.sign_key and not a.producer, "ci_outbox_required")
    if a.record:
        p = rpc("record", kind="project", id=a.project)
        sources = p["result"].get("dependencies", {}).get("sources", {})
        require(
            any(
                s.get("id") == a.repository_id and s.get("repo", "").lower() == a.repository.lower()
                for s in sources.values()
            ),
            "enrolled_github_repository_required",
        )
        return p["instance"]
    return None


def collect(a, fetch=None):
    target = destination(a)
    private_root = directory() / ".ci-collect" / str(a.repository_id)
    private_root.parent.mkdir(mode=0o700, exist_ok=True)
    private(private_root.parent)
    private_root.mkdir(mode=0o700, exist_ok=True)
    private(private_root)
    fd = lock(private_root)
    try:
        key = sha(encode([SOURCE, a.project, a.producer, target]))
        path = private_root / (key + ".json")
        quota = private_root / "quota.json"
        usage = read(quota) if quota.exists() else {}
        state = dict(sequence=0, known={})
        if target and path.exists():
            state = read(path)
            require(state.pop("checksum", None) == sha(encode(state)), "ci_cursor_integrity")
        if a.rescan:
            require(target and not state.get("flush"), "ci_resume_pending_delivery")
            state = dict(sequence=state["sequence"], known={})
        start = state["sequence"]
        at = int(time.time())
        day = at // DAY
        if usage.get("day") != day:
            usage = dict(day=day, used=0, retry=usage.get("retry", 0))
        limit = min(a.requests, DAILY_LIMIT - usage["used"])
        require(limit > 0 and at >= usage.get("retry", 0), "ci_request_budget_or_backoff")
        calls = emitted = 0
        fetch = fetch or Reader(a)

        def get(path, etag):
            nonlocal calls
            calls += 1
            usage["used"] += 1
            save(quota, usage)
            try:
                return fetch(path, etag)
            except Exception as exc:
                usage["retry"] = getattr(exc, "retry", int(time.time()) + 60)
                save(quota, usage)
                raise

        def checkpoint():
            if target:
                page = encode(dict(state, checksum=sha(encode(state))))
                require(len(page) <= 1 << 20, "ci_cursor_full")
                save(path, page)

        def drain():
            batch = state["flush"]
            publish(a, state, target, batch["events"], batch["complete"])
            del state["flush"]
            checkpoint()

        if "flush" in state:
            drain()
        if not state.get("verified"):
            repo, _ = get("", None)
            check_identity(a, repo)
            state["verified"] = True
        lower, upper = (day - a.days + 1) * DAY, (day + 1) * DAY - 1
        scan = state.setdefault(
            "scan",
            dict(
                days=a.days,
                ranges=[[lower, upper, 1, None]],
                pending=[],
                seen={},
                known={},
                since=lower,
                open=0,
                cached=0,
                attempts=0,
                missing=0,
                at=at,
                batch=[],
            ),
        )
        require(scan["days"] == a.days, "ci_finish_pending_window")
        checkpoint()
        while calls < limit and (scan["pending"] or scan["ranges"]):
            if scan["pending"]:
                events = next_attempt(a, scan, get)
                emitted += len(events)
                scan["batch"].extend(events)
                if len(scan["batch"]) >= 480:
                    publish(a, state, target, scan["batch"], False)
                    scan["batch"] = []
            else:
                runs(a, state, scan, get)
            checkpoint()
        pending = bool(scan["pending"] or scan["ranges"])
        complete = not pending and not scan["open"] and not scan["missing"]
        if not pending:
            state["known"] = scan["known"]
            state["unchanged"] = scan.get("unchanged") if complete else None
            del state["scan"]
        # Stage the exact tail before issuing a receipt. A retry after a crash
        # drains that same page before accumulating data from a later poll.
        state["flush"] = dict(events=scan["batch"], complete=complete)
        scan["batch"] = []
        checkpoint()
        drain()
        return dict(
            project=a.project,
            repository_id=a.repository_id,
            since=scan["since"],
            scan_started=scan["at"],
            complete=complete,
            pending=pending,
            open=scan["open"],
            missing=scan["missing"],
            cached=scan["cached"],
            attempts=scan["attempts"],
            requests=calls,
            remaining=DAILY_LIMIT - usage["used"],
            events=emitted,
            recorded=a.record,
            exported=state["sequence"] - start,
            sequence=state["sequence"],
        )
    finally:
        os.close(fd)


def main():
    p = Parser(prog="millwright ci collect", description=__doc__, allow_abbrev=False)
    p.add_argument("repository", metavar="OWNER/REPO")
    p.add_argument("--project", required=True)
    p.add_argument("--repository-id", required=True, type=int)
    p.add_argument("--days", type=int, default=7, help="run creation dates in UTC, including today (1-29)")
    p.add_argument("--requests", type=int, default=30, help="metadata calls per invocation (1-150)")
    p.add_argument(
        "--rescan", action="store_true", help="discard the cached scan and re-read all selected attempts"
    )
    p.add_argument("--app-stdin", action="store_true", help="read the CI issuer's private grant from stdin")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--record", action="store_true", help="append to the local enrolled project")
    mode.add_argument("--outbox", type=Path, help="write signed private pages instead of recording locally")
    p.add_argument("--sign-key", type=Path, help="private Ed25519 observation key for outbox")
    p.add_argument("--producer", help="pinned outbox producer identity")
    try:
        result = collect(p.parse_args())
        print(json.dumps(dict(schema=1, ok=True, result=result)))
        return 0
    except (Invalid, Error) as exc:
        reason = str(exc)
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        subprocess.SubprocessError,
        http.client.HTTPException,
        RecursionError,
        OverflowError,
    ):
        reason = "invalid_ci_metadata_or_transport"
    print(json.dumps(dict(schema=1, ok=False, reason=reason)))
    return 2


if __name__ == "__main__":
    sys.exit(main())
