"""Read-only checks for a protected GitHub release driver. Never execute artifact contents."""
import json
import re
import subprocess
import sys
from time import monotonic


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def matches_commit(candidate, commit):
    return (commit["tree"]["sha"] == candidate["tree"]
            and [p["sha"] for p in commit["parents"]] == [candidate["parent"]])


def qualifies(run, revision, workflow, job_name, step_name):
    if (run["headSha"], run["event"], run["headBranch"], run["workflowDatabaseId"]) != (
        revision, "push", "main", workflow
    ):
        return False
    jobs = [j for j in run["jobs"] if j["name"] == job_name]
    if len(jobs) != 1 or jobs[0]["conclusion"] != "success":
        return False
    steps = [s for s in jobs[0]["steps"] if s["name"] == step_name]
    return (run["status"] == "completed" and run["conclusion"] == "success"
            and len(steps) == 1 and steps[0]["conclusion"] == "success")


class GitHub:
    def __init__(self, repository):
        require(re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repository), "repository")
        self.repo = repository

    def gh(self, *args, timeout=90, stderr=None):
        return json.loads(subprocess.check_output(
            ["gh", *args], timeout=timeout, stdin=subprocess.DEVNULL, stderr=stderr
        ))

    def api(self, path):
        endpoint = "repos/" + self.repo + path
        if path != "/git/ref/heads/main" and not re.fullmatch(r"/git/commits/[0-9a-f]{40}", path):
            return self.gh("api", endpoint)

        # A failed handshake has no Git answer. Repeat just that GET, within its original budget.
        deadline = monotonic() + 90
        try:
            return self.gh("api", endpoint, stderr=subprocess.PIPE)
        except subprocess.CalledProcessError as error:
            message = (error.stderr or b"").strip()
            expected = f'Get "https://api.github.com/{endpoint}": net/http: TLS handshake timeout'
            remaining = deadline - monotonic()
            if error.returncode != 1 or message != expected.encode() or remaining <= 0:
                if message:
                    print(message.decode(errors="replace"), file=sys.stderr)
                raise
        print("Retrying one GitHub Git read after a TLS handshake timeout", file=sys.stderr)
        return self.gh("api", endpoint, timeout=remaining)

    def head(self):
        return self.api("/git/ref/heads/main")["object"]["sha"]

    def ready(self, candidate, workflow, job_name, step_name):
        """None means no eligible completed run yet. A wrong tree or failed gate stops release."""
        require(candidate["repository"] == self.repo, "wrong_repository")
        head = self.head()
        if head == candidate["parent"]:
            return None
        commit = self.api("/git/commits/" + head)
        require(matches_commit(candidate, commit) and commit["sha"] == head, "unexpected_merge")
        rows = self.gh("run", "list", "-R", self.repo, "--branch", "main", "--commit", head,
                       "--event", "push", "--workflow", str(workflow), "--json", "databaseId,status",
                       "--limit", "2")
        if not rows or rows[0]["status"] != "completed":
            return None
        require(len(rows) == 1, "ambiguous_run")
        run = self.gh("run", "view", str(rows[0]["databaseId"]), "-R", self.repo, "--json",
                      "databaseId,attempt,conclusion,event,headBranch,headSha,jobs,status,url,workflowDatabaseId,workflowName")
        require(run["databaseId"] == rows[0]["databaseId"]
                and qualifies(run, head, workflow, job_name, step_name), "unqualified_run")
        require(head == self.head(), "superseded")
        return run

    def release(self, version, commit, assets, notes, release_id=None):
        """Reconcile an existing draft or publication by ID, target, body and all asset digests."""
        tag = "v" + version
        if release_id is None:
            rows = [r for r in self.api("/releases?per_page=100") if r["tag_name"] == tag]
            if not rows:
                return None
            require(len(rows) == 1, "ambiguous_release")
            release_id = rows[0]["id"]
        release = self.api("/releases/" + str(release_id))
        require(release["id"] == release_id and release["tag_name"] == tag
                and release["target_commitish"] == commit and not release["prerelease"]
                and release["body"].replace("\r\n", "\n").strip() == notes.strip(), "unexpected_release")
        files = release["assets"]
        require(bool(assets) and len(assets) == len(files)
                and all(f["state"] == "uploaded" for f in files)
                and {f["name"]: f["digest"] for f in files} == {k: "sha256:" + v for k, v in assets.items()},
                "unexpected_assets")
        if not release["draft"]:
            ref = self.api("/git/ref/tags/" + tag)["object"]
            require(ref["type"] == "commit" and ref["sha"] == commit, "tag_moved")
        return release
