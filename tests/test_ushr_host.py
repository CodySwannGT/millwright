"""Offline host policy checks. Optionally exercise the actual upstream Linux release."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

from helper import ROOT, image, needs

SCRIPT = ROOT / "scripts" / "ushr_status.sh"
BOOTSTRAP = SCRIPT.with_name("ushr_bootstrap.sh")
C = dict(name="garden", region="us-east-1", label="garden-ci", appId=0, target="garden/tools", slots=2,
         githubParameter="/millwright/garden/key", trustedRepositories=[], runnerGroupId=0)
ORG = dict(C, target="garden", runnerGroupId=14, trustedRepositories=["garden/tools"])
SOURCE = SCRIPT.read_text().split("<<'PY'\n")[1].split("\nPY\n")[0]
host = {"__name__": "ushr_host"}
exec(compile(SOURCE, str(SCRIPT), "exec"), host)


class UshrHost(unittest.TestCase):
    def test_source_and_scope(self):
        subprocess.run(["bash", "-n", BOOTSTRAP], check=True)
        subprocess.run(["sh", "-n", SCRIPT], check=True)
        self.assertIn(host["IMAGE"], BOOTSTRAP.read_text())
        for c in (C, ORG):
            host["validate"](c)
            config = host["config"](c, 18, "test")
            self.assertEqual(config["labels"], [c["label"]])
            self.assertEqual(config["source"]["type"], "scaleset")
            self.assertEqual(config["driver"]["volumes"], [])
            self.assertEqual(config["driver"]["group_add"], [])
            self.assertFalse(config["driver"]["build_cache"])
            scope, = config["orgs" if c == ORG else "repos"]
            self.assertEqual(scope["scale_sets"], [{"name": "garden-ci", "max_runners": 2}])
            self.assertEqual(scope.get("runner_group_id", 0), c["runnerGroupId"])
            self.assertNotIn("docker.sock", json.dumps(config))
        for changes in [dict(target="garden"), dict(label="self-hosted"), dict(slots=-1),
                        dict(target="garden/.."), dict(githubParameter="unscoped"),
                        dict(target="garden", trustedRepositories=["else/where"], runnerGroupId=9),
                        dict(target="garden", trustedRepositories=["garden/tools"], runnerGroupId=1)]:
            with self.assertRaises(ValueError):
                host["validate"](dict(C, **changes))

    def test_binding_and_authority(self):
        choose = host["choose"]
        self.assertEqual(choose(C, "12", ""), 12)
        self.assertEqual(choose(C, "12", "12"), 12)
        self.assertEqual(choose(dict(C, appId=12), "", ""), 12)
        for c, supplied, prior in [(C, "", ""), (C, "-1", ""), (C, "2", "3"),
                                   (dict(C, appId=9), "8", ""), (dict(C, githubParameter=""), "2", "")]:
            with self.assertRaises(ValueError):
                choose(c, supplied, prior)
        installation = dict(app_id=9, account=dict(login="Garden"), repository_selection="selected",
                            permissions=dict(actions="read", administration="write", metadata="read"))
        host["check_installation"](C, 9, installation)
        for change in [dict(permissions=dict(installation["permissions"], contents="write")),
                       dict(app_id=7), dict(suspended_at="today"), dict(repository_selection="all"),
                       dict(account=dict(login="another")), dict(permissions=dict(actions="read"))]:
            with self.assertRaises(ValueError):
                host["check_installation"](C, 9, dict(installation, **change))
        group = dict(id=14, visibility="selected", default=False, inherited=False, allows_public_repositories=False)
        host["check_group"](ORG, group)
        for change in [dict(id=19), dict(default=True), dict(inherited=True), dict(visibility="all"),
                       dict(allows_public_repositories=True)]:
            with self.assertRaises(ValueError):
                host["check_group"](ORG, dict(group, **change))
        repo = dict(private=True, full_name="Garden/tools")
        host["check_repositories"](ORG, dict(total_count=1, repositories=[repo]))
        for listing in [dict(total_count=2, repositories=[repo]),
                        dict(total_count=1, repositories=[dict(repo, private=False)]),
                        dict(total_count=1, repositories=[dict(repo, full_name="Garden/foreign")])]:
            with self.assertRaises(ValueError):
                host["check_repositories"](ORG, listing)

    def test_private_session_observations(self):
        observe = host["observation"]
        prefix = b"2026/12/16 19:42:02 INFO "
        record = dict(last=0, completed=False)
        self.assertIsNone(observe(prefix + b"scale set ready scope=private", record, 8))
        record = observe(prefix + b"Getting next message lastMessageID=300", record, 9)
        self.assertEqual(record, dict(last=9, completed=False))
        record = observe(prefix + b"job completed scope=private repo=private job=private result=succeeded", record, 10)
        self.assertEqual(record, dict(last=9, completed=True))
        record = observe(prefix + b"scale set listener exited, restarting scope=private", record, 11)
        self.assertEqual(record, dict(last=0, completed=True))

    @needs("the ushr archive in USHR_TEST_RELEASE and the Docker image ubuntu:24.04",
           lambda: os.getenv("USHR_TEST_RELEASE") and image("ubuntu:24.04"))
    def test_upstream_release(self):
        path = Path(os.environ["USHR_TEST_RELEASE"])
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertIn(digest + "  $tmp/ushr.tgz", BOOTSTRAP.read_text())
        with tempfile.TemporaryDirectory() as tmp, tarfile.open(path) as archive:
            root = Path(tmp)
            for target, expected in host["HASHES"].items():
                data = archive.extractfile(target).read()
                self.assertEqual(hashlib.sha256(data).hexdigest(), expected)
                (root / target).write_bytes(data)
                (root / target).chmod(0o755)
            for kind, c in [("repo", C), ("org", ORG)]:
                (root / kind).write_text(json.dumps(host["config"](c, 6, "test")))
            (root / "controller").write_text(json.dumps(dict(version="1", listen="127.0.0.1:7080",
                token="test", policy=dict(type="priority"), dispatch_ledger_path="/tmp/dispatch")))
            (root / "probe").write_text("""
set -eu
./ushr --version
./ushr-agent --version
./ushr-controller --version
./ushr-controller --config controller &
sleep 1
exec 3<> /dev/tcp/127.0.0.1/7080
printf 'GET /metrics HTTP/1.0\\r\\nAuthorization: Bearer test\\r\\n\\r\\n' >&3
cat <&3 | grep '^ushr_controller_agents_active 0'
for scope in repo org; do
    if ./ushr-agent --worker --config "$scope" 2>"/tmp/$scope"; then exit 1; fi
    grep -F '/run/ushr-private/app.pem' "/tmp/$scope"
done
""")
            root.chmod(0o755)
            for name in ("probe", "controller", "repo", "org"):
                (root/name).chmod(0o644)
            output = subprocess.check_output(["docker", "run", "--rm", "--platform=linux/amd64", "--pull=never",
                "--network=none", "--cap-drop=ALL", "--read-only", "--tmpfs=/tmp", "--user=1201:1201",
                "--mount", f"type=bind,src={root},dst=/probe,readonly", "-w", "/probe", "ubuntu:24.04",
                "bash", "probe"], text=True, timeout=45)
            self.assertIn("ushr " + host["VERSION"], output)
