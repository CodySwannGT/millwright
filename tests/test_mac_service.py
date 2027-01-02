"""A factory's service on a Mac runs without the limits of macOS, and an existing one gets that without losing work."""
import json
import os
import plistlib
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import provision

LAUNCHCTL = """#!/bin/sh
echo "$*" >>"$FAKE/calls"
case $1 in
print) test -e "$FAKE/loaded/${2##*/}" ;;
bootout) rm "$FAKE/loaded/${2##*/}" ;;
bootstrap)
  if [ -e "$FAKE/refuses" ] && grep -q Interactive "$3"; then echo "Bootstrap failed: 5" >&2; exit 5; fi
  cp "$3" "$FAKE/loaded/$(basename "$3" .plist)" ;;
esac
"""
SYSTEMCTL = """#!/bin/sh
case $2 in
enable) touch "$FAKE/loaded/$4" ;;
is-active) test -e "$FAKE/loaded/$3" ;;
esac
"""
PS = """#!/bin/sh
cat "$FAKE/processes"
"""


class Service(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.prefix, self.home = self.root / "site", self.root / "state"
        (self.root / "bin").mkdir()
        (self.root / "loaded").mkdir()
        (self.root / "processes").write_text("  1 /sbin/launchd\n")
        for name, text in (("launchctl", LAUNCHCTL), ("systemctl", SYSTEMCTL), ("ps", PS)):
            (self.root / "bin" / name).write_text(text)
            (self.root / "bin" / name).chmod(0o755)
        self.path = f"{self.root / 'bin'}:/usr/bin:/bin"
        self.enterContext(patch.dict(os.environ, HOME=str(self.root), PATH=self.path, FAKE=str(self.root)))
        self.enterContext(patch.object(provision.platform, "system", lambda: "Darwin"))
        self.enterContext(patch.object(provision.time, "sleep", lambda _: None))
        self.state = dict(rev=7, paused=False)
        self.attempts, self.suites, self.asked = [], [], []
        self.agents = self.root / "Library/LaunchAgents"

    def mw(self, op, **kw):
        """The factory, as far as this needs it. What it is asked goes into the same list as what launchctl is told."""
        if op in ("pause", "resume"):
            self.assertEqual(kw["expected"], self.state["rev"])
            self.state.update(rev=self.state["rev"] + 1, paused=op == "pause")
            with (self.root / "calls").open("a") as f:
                f.write(op + "\n")
            return dict(self.state)
        return dict(instance=dict(self.state)) if op == "status" else dict(attempt=self.attempts, suite=self.suites)[kw["kind"]]

    def register(self, **cfg):
        return provision.register(self.prefix, self.home, cfg, self.mw)

    def calls(self, *words):
        path = self.root / "calls"
        return [x.split()[0] for x in (path.read_text().splitlines() if path.exists() else []) if x.split()[0] in words]

    def unit(self, label):
        return self.agents / (label + ".plist")

    def existing(self, **changes):
        """A factory that was set up before: its service runs, without the key."""
        (label,), _ = self.register()
        unit = plistlib.loads(self.unit(label).read_bytes())
        del unit["ProcessType"]
        unit.update(changes)
        for path in (self.unit(label), self.root / "loaded" / label):
            path.write_bytes(plistlib.dumps(unit))
        (self.root / "calls").unlink()
        return label, self.unit(label).read_bytes()

    def test_a_new_service_has_no_limit_and_its_updater_keeps_it(self):
        labels, waiting = self.register(watch=True, feed="https://example.invalid/feed")
        self.assertEqual((len(labels), waiting), (2, []))
        main, updates = (plistlib.loads((self.root / "loaded" / x).read_bytes()) for x in labels)
        self.assertEqual((main["ProcessType"], "ProcessType" in updates), ("Interactive", False))
        self.assertEqual(main["ProgramArguments"][1:], [str(self.prefix / "supervise.py"), str(self.prefix)])
        # Once more: nothing is different, so nothing is stopped or paused.
        self.assertEqual(self.register(watch=True, feed="https://example.invalid/feed"), (labels, []))
        self.assertEqual(self.calls("bootout", "pause", "bootstrap"), ["bootstrap", "bootstrap"])

    def test_an_existing_service_is_renewed_while_new_work_is_paused(self):
        label, _ = self.existing(EnvironmentVariables=dict(MW_HOME=str(self.home), PATH="/its/own:/usr/bin"))
        self.assertEqual(self.register(), ([label], []))
        unit = plistlib.loads(self.unit(label).read_bytes())
        self.assertEqual((unit["ProcessType"], unit["EnvironmentVariables"]["PATH"]), ("Interactive", "/its/own:/usr/bin"))
        self.assertEqual((self.root / "loaded" / label).read_bytes(), self.unit(label).read_bytes())
        self.assertEqual(self.calls("pause", "bootout", "bootstrap", "resume"), ["pause", "bootout", "bootstrap", "resume"])
        self.assertFalse(self.state["paused"])

    def test_running_work_is_never_cut_off(self):
        label, before = self.existing()
        request = f"  77 python3 {self.prefix}/versions/{'a' * 64}/engine/controller.py backup.create\n"
        for name, attempts, suites, processes in (
                ("ticket", [dict(state="done"), dict(state="active")], [], ""),
                ("checks", [], [dict(state="running", expires=time.time() + 60)], ""),
                ("backup", [], [], request)):
            with self.subTest(name):
                self.attempts, self.suites = attempts, suites
                (self.root / "processes").write_text(processes)
                self.assertEqual(self.register(), ([label], [label]))
                self.assertEqual((self.unit(label).read_bytes(), (self.root / "loaded" / label).read_bytes()), (before, before))
                self.assertEqual((self.calls("bootout", "bootstrap"), self.state["paused"]), ([], False))
        # What has ended, or belongs to another installation, does not hold it up.
        self.attempts, self.suites = [dict(state="done")], [dict(state="running", expires=time.time() - 1)]
        (self.root / "processes").write_text(request.replace(str(self.prefix), "/another"))
        self.assertEqual(self.register(), ([label], []))

    def test_the_old_service_comes_back_when_the_new_one_does_not_start(self):
        label, before = self.existing()
        (self.root / "refuses").touch()
        with self.assertRaisesRegex(RuntimeError, "launchctl failed"):
            self.register()
        self.assertEqual((self.unit(label).read_bytes(), (self.root / "loaded" / label).read_bytes()), (before, before))
        self.assertFalse(self.state["paused"])
        self.assertEqual([x.name for x in self.agents.iterdir()], [label + ".plist"])

    def test_a_pause_that_is_not_ours_stays(self):
        label, before = self.existing()
        self.state["paused"] = True
        self.assertEqual(self.register(), ([label], []))
        self.assertEqual((self.calls("pause", "resume"), self.state), ([], dict(rev=7, paused=True)))
        # Somebody changes the factory while the service is renewed.
        for path in (self.unit(label), self.root / "loaded" / label):
            path.write_bytes(before)
        self.state["paused"] = False
        real = provision.occupied

        def later(*args):
            self.state["rev"] += 1
            return real(*args)

        with patch.object(provision, "occupied", later):
            self.register()
        self.assertEqual((self.calls("resume"), self.state), ([], dict(rev=9, paused=True)))

    def test_any_other_difference_is_still_refused(self):
        for changes in (dict(ThrottleInterval=5), dict(ProgramArguments=["/bin/sh"]), dict(Nice=5),
                        dict(EnvironmentVariables=dict(MW_HOME="/another", PATH="/usr/bin"))):
            with self.subTest(changes):
                label, before = self.existing(**changes)
                with self.assertRaisesRegex(ValueError, "existing unit differs"):
                    self.register()
                self.assertEqual((self.unit(label).read_bytes(), self.calls("bootout", "pause")), (before, []))
                self.unit(label).unlink()
        label, _ = self.existing()
        for broken in ("not a property list", "<?xml version='1.0'?><plist><dict>", ""):
            with self.subTest(broken):
                self.unit(label).write_text(broken)
                with self.assertRaisesRegex(ValueError, "existing unit differs"):
                    self.register()

    def test_a_linux_unit_stays_as_it_was(self):
        with patch.object(provision.platform, "system", lambda: "Linux"):
            (label,), waiting = self.register()
            unit = (self.root / ".config/systemd/user" / (label + ".service")).read_text()
            self.assertEqual(self.register(), ([label], []))
        self.assertEqual(waiting, [])
        self.assertEqual(unit, f"[Unit]\nDescription=Millwright\n[Service]\nEnvironment=PATH={self.path}\nEnvironment=MW_HOME={self.home}\n"
                         f"ExecStart={sys.executable} {self.prefix}/supervise.py {self.prefix}\nRestart=always\nRestartSec=15\n"
                         "[Install]\nWantedBy=default.target\n")

    def test_the_report_says_what_waits_and_enables_nothing_before(self):
        asked = []

        def run(*args, **_):
            asked.append(args[1])
            return json.dumps(dict(result=dict(uuid="u", ready=True, native_logins={}, instance=dict(self.state, autonomous=False))))

        config = dict(prefix=str(self.prefix), home=str(self.home), hostname=provision.platform.node(), installer="", public="",
                      feed="f", service=True, autonomous=True)
        with patch.object(provision, "run", run), patch.object(provision.os, "getuid", lambda: 501):
            for waiting in (["org.millwright.x"], []):
                asked.clear()
                with patch.object(provision, "register", lambda *_: (["org.millwright.x"], waiting)):
                    report = provision.local(config)
                self.assertEqual((report["services"], report.get("waiting", [])), (["org.millwright.x"], waiting))
                self.assertEqual(("when nothing runs" in report["next"], "configure" in asked), (bool(waiting), not waiting))


def load_tests(*_):
    return unittest.TestSuite(Service(name) for name in vars(Service) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
