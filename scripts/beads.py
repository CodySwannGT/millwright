#!/usr/bin/env python3
"""Project a single hosted GitHub route into a private Beads work graph. Never push."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def project(graph, repo, route, tickets):
    """Only manage the title and description of deferred reference epics."""
    graph = Path(graph).absolute()
    graph.mkdir(mode=0o700, exist_ok=True)
    require(graph.resolve() == graph and graph.is_dir() and graph.stat().st_uid == os.getuid()
            and not graph.stat().st_mode & 0o077, "Use an owner-only directory outside source control")
    require(re.fullmatch(r"[\w.-]+/[\w.-]+", repo) and ".." not in repo, "Invalid repository")
    require(not any((p / ".git").exists() for p in graph.parents), "Use a private non-Git directory")
    env = dict(HOME=str(graph), PATH=os.environ["PATH"], USER="millwright", DO_NOT_TRACK="1",
               BD_DISABLE_METRICS="1", DOLT_DISABLE_METRICS="true", BEADS_NO_AUTO_UPDATE="1",
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null")

    def bd(*args):
        result = subprocess.run(["bd", "--sandbox", "--json", *args], cwd=graph, env=env,
                                check=True, capture_output=True, text=True, timeout=60)
        return json.loads(result.stdout) if args[0] != "init" else None

    with (graph / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        binding = graph / "repository"
        if not binding.exists():
            require(set(graph.iterdir()) == {graph / ".lock"}, "Refusing to adopt existing state")
            binding.write_text(repo)
        require(binding.read_text() == repo, "Graph belongs to a different repository")
        if not (graph / ".beads").exists():
            bd("init", "--skip-hooks", "--skip-agents", "--prefix", "mw")
        prior = {}
        for item in bd("list", "--all", "--limit", "0", "--label", "mw-reference"):
            if item.get("issue_type") != "epic" or not item.get("external_ref") or item.get("parent"):
                continue
            ref = item["external_ref"]
            require(ref not in prior and item["status"] == "deferred", "Conflicting reference epics")
            prior[ref] = item
        counts = dict(created=0, updated=0, unchanged=0)
        for t in tickets:
            match = re.fullmatch(re.escape(route) + r"/([1-9][0-9]*)", t.get("external", ""))
            if not match:
                continue
            number = match[1]
            ref = f"https://github.com/{repo}/issues/{number}"
            state = "disputed" if t.get("dispute") else "closed" if t["external_closed"] else "open"
            title = f"GitHub #{number} [{state}] {t['title']}"[:200]
            detail = f"Reference only. Check Millwright ticket {t['id']} for current authority. {ref}"
            fields = ["--title=" + title, "--description=" + detail]
            if ref not in prior:
                bd("create", "--type=epic", "--status=deferred", "--labels=mw-reference",
                   "--external-ref=" + ref, *fields)
                counts["created"] += 1
            elif (prior[ref]["title"], prior[ref].get("description")) != (title, detail):
                bd("update", prior[ref]["id"], *fields)
                counts["updated"] += 1
            else:
                counts["unchanged"] += 1
        return counts


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--graph", required=True, type=Path)
    parser.add_argument("--route", help="One of the project's trusted issue lists. The first one by default")
    parser.add_argument("--bin", type=Path, default=Path(__file__).resolve().parents[1] / "bin/millwright")
    args = parser.parse_args()

    def rpc(op, **params):
        result = subprocess.run([args.bin, "rpc"], input=json.dumps(dict(schema=1, op=op, args=params)),
                                capture_output=True, text=True, timeout=600)
        reply = json.loads(result.stdout)
        require(reply["ok"], reply["reason"])
        return reply["result"]

    owner = rpc("record", kind="project", id=args.project)
    route = args.route or owner["tracker"]
    require(route in [owner["tracker"], *owner.get("trackers", [])], "Expected a trusted issue list of this project")
    r = rpc("record", kind="route", id=route)
    require(r["project"] == args.project and r.get("hosted") and r["provider"] == "github"
            and r["origin"] == "https://api.github.com", "Expected a hosted GitHub.com route")
    sync = rpc("integrations.sync", id=route)
    require(sync["complete"], sync.get("reason", "Incomplete issue sync"))
    tickets = [t for t in rpc("list", kind="ticket") if t["project"] == args.project]
    print(json.dumps(project(args.graph, r["target"], route, tickets)))


if __name__ == "__main__":
    main()
