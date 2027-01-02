"""The factory says whether its machine has enough room for its work, from what it measured over days."""
import hashlib
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_faults as shared

import machine_room
import ops_health
import work

DAY, STEP = 86400, 300
MONDAY = 20000 * DAY
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))


class Room(shared.Case):
    def setUp(self):
        super().setUp()
        self.proc = self.root / "proc"
        (self.proc / "pressure").mkdir(parents=True)
        self.at, self.busy, self.real = MONDAY, True, False
        self.ran = self.processor = self.memory = self.disk = self.host = 1000.0
        self.show()
        place = lambda *parts: Path(*parts) if not str(parts[0]).startswith("/proc") else self.proc / Path(*parts).relative_to("/proc")
        for name, value in dict(Path=place, now=lambda: self.at).items():
            self.enterContext(patch.object(machine_room, name, value))
        self.enterContext(patch.object(machine_room.sys, "platform", "linux"))
        real = work.busy_here
        self.enterContext(patch.object(work, "busy_here", lambda c, at: real(c, at) if self.real else self.busy))

    def show(self):
        """What a Linux machine shows. Two processors, and lines that do not matter here."""
        rows = [f"cpu{n} 0 0 9 9 9 9 {int(self.ran * 5e8)} {int(self.processor * 5e8)} 77" for n in (0, 1)]
        (self.proc / "schedstat").write_text("\n".join(["version 17", "timestamp 5", rows[0], "domain0 03 1 2 3", rows[1]]) + "\n")
        (self.proc / "stat").write_text(f"cpu  5 5 5 5 5 5 5 {int(self.host * os.sysconf('SC_CLK_TCK'))} 9 9\ncpu0 1 1 1 1 1 1 1 1 1 1\n")
        for name, full in (("memory", self.memory), ("io", self.disk)):
            (self.proc / "pressure" / name).write_text(
                f"some avg10=9.00 avg60=9.00 avg300=9.00 total=99999999999\nfull avg10=0.00 avg60=0.00 avg300=0.00 total={int(full * 1e6)}\n")

    def step(self, seconds=STEP, processor=0, memory=0, disk=0, host=0):
        """Time goes on. The others say which part of it work had to wait for that, or the host took."""
        self.at += seconds
        self.ran += seconds
        waited = seconds * processor / (1 - processor)
        self.processor += waited
        self.host += host * (seconds + waited)
        self.memory += seconds * memory
        self.disk += seconds * disk
        self.show()
        machine_room.look(self.c, self.at)

    def day(self, hours=2, **waits):
        """One day on which the factory works this long, and then nothing until the next one."""
        start = self.at
        self.busy = True
        machine_room.look(self.c, self.at)
        for _ in range(hours * 3600 // STEP):
            self.step(**waits)
        self.busy = False
        self.step()
        self.at = start + DAY

    def report(self):
        """In the evening of the last day."""
        with patch.object(machine_room, "now", lambda: self.at - DAY // 2):
            return machine_room.report(self.c)

    def short(self):
        return [(row["what"], row["days"], row["of"], row["minutes_a_day"]) for row in self.report().get("short", [])]

    def test_a_machine_with_room_is_ready(self):
        for _ in range(7):
            self.day(processor=.1, memory=.05, disk=.15)
        self.assertEqual(self.report(), dict(state="ready", days=7))

    def test_each_shortage_is_named_with_what_it_costs(self):
        for what in machine_room.WHAT:
            with self.subTest(what):
                self.c.delete("telemetry", "machine")
                for _ in range(7):
                    self.day(**{what: .5})
                found = self.report()
                self.assertEqual((found["state"], self.short()), ("short", [(what, 7, 7, 60)]))
                self.assertEqual(found["short"][0]["say"], f"Work waited for the {what} on 7 of 7 days, about 60 minutes a day.")
                self.assertEqual(any("TMPDIR" in x for x in found["short"][0]["options"]), what == "disk")

    def test_time_that_the_host_of_a_virtual_machine_takes_is_named(self):
        ask = "Ask for reserved processors"
        for _ in range(4):
            self.day(processor=.1, host=.15)  # Neither would be a shortage alone.
        row, = self.report()["short"]
        self.assertEqual((row["what"], row["minutes_a_day"], row["taken_by_host"]), ("processor", 30, 18))
        self.assertIn("The host of this virtual machine took about 18 of them.", row["say"])
        self.assertTrue(row["options"][0].startswith(ask))
        self.c.delete("telemetry", "machine")
        for _ in range(4):
            self.day(processor=.3, disk=.3)
        for row in self.report()["short"]:
            self.assertEqual(("taken_by_host" in row, "virtual machine" in row["say"], any(ask in x for x in row["options"])), (False, False, False))
        # A system that does not show it still shows the rest.
        self.c.delete("telemetry", "machine")
        (self.proc / "stat").unlink()
        write, self.show = self.show, lambda: (write(), (self.proc / "stat").unlink())
        for _ in range(3):
            self.day(processor=.5, host=.4)
        self.assertEqual(self.short(), [("processor", 3, 3, 60)])

    def test_on_a_shared_machine_a_virtual_one_is_offered_and_a_container_is_not(self):
        for what in machine_room.WHAT:
            last = machine_room.options(self.c, what)[-1]
            for part in ("machine of its own", "virtual machine with reserved processors and memory", "the owner decides", "A container does not help"):
                self.assertIn(part, last)
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import factory_common
        import factory_control

        trust = self.root / "trust.pem"
        trust.write_text("x")
        plan = factory_control.plan(self.root / "forge", dict(factory_common.example("ssh"), trust=str(trust)))
        self.assertIn("virtual machine with reserved processors and memory", plan["placement"])

    def test_the_reports_of_a_project_point_to_it(self):
        ask = lambda op, **a: self.c.call(op, dict(a, project="one")).get("machine")
        both = lambda: (ask("mission.status"), ask("quality.guardrails"))
        self.assertEqual(both(), (None, None))
        for _ in range(3):
            self.day(disk=.5)
        with patch.object(machine_room, "now", lambda: self.at - DAY // 2):
            found, again = both()
            # Once in each report, also when one holds the other.
            self.assertNotIn("machine", self.c.call("mission.status", dict(project="one", guardrails=True))["guardrails"])
        self.assertEqual(found, again)
        self.assertEqual((found["state"], found["say"]), ("short", ["Work waited for the disk on 3 of 3 days, about 60 minutes a day."]))
        self.assertIn("health", found["next"])

    def test_several_shortages_are_all_named(self):
        for _ in range(3):
            self.day(processor=.25, disk=.4)
        self.assertEqual(self.short(), [("processor", 3, 3, 30), ("disk", 3, 3, 48)])

    def test_other_work_for_a_day_or_two_changes_nothing_and_what_comes_back_does(self):
        for days, bad in ((7, (3,)), (7, (0, 6)), (5, (0, 2)), (4, (1,))):
            with self.subTest(days=days, bad=bad):
                self.c.delete("telemetry", "machine")
                for n in range(days):
                    self.day(processor=.9 if n in bad else 0)
                self.assertEqual(self.report(), dict(state="ready", days=days))
        self.c.delete("telemetry", "machine")
        for n in range(7):
            self.day(processor=.5 if n in (0, 3, 6) else 0)
        self.assertEqual(self.short(), [("processor", 3, 7, 60)])

    def test_days_with_and_without_room_give_no_answer_until_there_are_three_of_one_kind(self):
        for days, bad in ((3, (1,)), (3, (0, 2)), (4, (2, 3))):
            with self.subTest(days=days, bad=bad):
                self.c.delete("telemetry", "machine")
                for n in range(days):
                    self.day(disk=.5 if n in bad else 0)
                found = self.report()
                self.assertEqual((found["state"], found["days"], "short" in found, "not_shown" in found), ("unknown", days, False, False))
                self.assertIn(f"Work waited for the disk on {len(bad)} of {days} days. That is between the two", found["next"])
        # One thing that is short is an answer, whatever the others do.
        self.c.delete("telemetry", "machine")
        for n in range(3):
            self.day(memory=.5, disk=.5 if n else 0)
        found = self.report()
        self.assertEqual((found["state"], self.short(), "next" in found), ("short", [("memory", 3, 3, 60)], False))

    def test_a_factory_that_works_on_three_days_a_week_and_loses_two_is_never_called_ready(self):
        self.c.delete("telemetry", "machine")
        for _ in range(4):
            for n in range(7):
                if n in (0, 2, 4):
                    self.day(disk=.5 if n != 2 else 0)
                else:
                    self.at += DAY
            self.assertEqual(self.report()["state"], "unknown")

    def test_a_burst_within_a_day_does_not_make_it_a_bad_one(self):
        for _ in range(4):
            self.busy = True
            machine_room.look(self.c, self.at)
            self.step(processor=.9)
            self.at -= STEP
            self.day()
        self.assertEqual(self.report()["state"], "ready")

    def test_a_factory_that_measured_too_little_says_that_it_does_not_know(self):
        self.assertEqual((self.report()["state"], self.report()["days"]), ("unknown", 0))
        self.day(disk=.9)
        self.day(disk=.9)
        found = self.report()
        self.assertEqual((found["state"], found["days"], "short" in found), ("unknown", 2, False))
        self.assertEqual(found["next"], "An answer needs 3 days of a week on which the factory works on this machine.")
        self.assertNotIn("not_shown", found)  # The system shows all of it. Only the days are missing.
        self.day(disk=.9)
        self.assertEqual(self.report()["state"], "short")
        # A day with hardly any work says nothing either.
        self.c.delete("telemetry", "machine")
        for n in range(5):
            self.busy = True
            machine_room.look(self.c, self.at)
            self.step(disk=.9)
            self.step(disk=.9)
            self.busy = False
            self.step()
            self.at += DAY - 3 * STEP
        self.assertEqual((self.report()["state"], self.report()["days"]), ("unknown", 0))

    def test_what_the_system_does_not_show_is_said_and_not_guessed(self):
        (self.proc / "pressure/io").unlink()
        self.show = lambda: None
        for _ in range(3):
            self.day()
        self.assertEqual(self.report(), dict(state="ready", days=3, not_shown=["disk"]))
        for name in ("schedstat", "pressure/memory"):
            (self.proc / name).write_text("something else\n")
        self.c.delete("telemetry", "machine")
        for _ in range(3):
            self.day()
        found = self.report()
        self.assertEqual((found["state"], found["not_shown"]), ("unknown", ["processor", "memory", "disk"]))

    def test_what_was_measured_on_too_few_days_is_not_covered_by_ready(self):
        full = self.show
        self.show = lambda: (full(), (self.proc / "pressure/io").unlink())
        self.day()
        self.show = full
        self.show()
        self.day()
        self.day()
        self.assertEqual(self.report(), dict(state="ready", days=3, not_shown=["disk"]))
        self.day()
        self.assertEqual(self.report(), dict(state="ready", days=4))

    def test_bad_days_count_also_when_few_were_measured(self):
        full = self.show
        for bad in (1, 2):
            with self.subTest(bad=bad):
                self.c.delete("telemetry", "machine")
                self.show = lambda: (full(), (self.proc / "pressure/io").unlink())
                self.day()
                self.show = full
                self.show()
                for n in range(2):
                    self.day(disk=.9 if n < bad else 0)
                found = self.report()
                self.assertEqual((found["state"], found["days"], "not_shown" in found), ("unknown", 3, False))
                self.assertIn(f"Work waited for the disk on {bad} of 2 days.", found["next"])
        self.day(disk=.9)
        self.assertEqual(self.short(), [("disk", 3, 3, 108)])

    def test_a_mac_shows_its_load_and_says_what_is_missing(self):
        with patch.object(machine_room.sys, "platform", "darwin"), patch.object(machine_room.os, "cpu_count", lambda: 10):
            for load, state in ((8, "ready"), (20, "short")):
                with self.subTest(load), patch.object(machine_room.os, "getloadavg", lambda: (load, 0, 0)):
                    self.c.delete("telemetry", "machine")
                    for _ in range(3):
                        self.day()
                    found = self.report()
                    self.assertEqual((found["state"], found["not_shown"]), (state, ["memory", "disk"]))
            self.assertEqual(self.short(), [("processor", 3, 3, 60)])  # Twice as much as fits: everything takes twice as long.
            # It shows only what is now, so the time between two looks gets what lies between them.
            self.c.delete("telemetry", "machine")
            self.busy = True
            for load in (20, 0, 0):
                with patch.object(machine_room.os, "getloadavg", lambda: (load, 0, 0)):
                    self.step()
            day, = self.c.need("telemetry", "machine")["days"].values()
            self.assertEqual((day["worked"], day["processor"]), (2 * STEP, STEP / 4))

    def test_only_time_in_which_the_factory_works_counts(self):
        for _ in range(4):
            self.busy = False
            start = self.at
            for _ in range(20):
                self.step(disk=1)  # Somebody else's work, while the factory has none.
            self.at = start
            self.day()
        self.assertEqual(self.report()["state"], "ready")
        self.assertEqual([day["worked"] for day in self.c.need("telemetry", "machine")["days"].values()], [7200] * 4)

    def test_sleep_a_new_start_and_a_changed_clock_are_left_out(self):
        machine_room.look(self.c, self.at)
        self.step(seconds=machine_room.GAP + 1, disk=1)  # Nobody looked for so long: the machine slept.
        self.assertEqual(self.c.need("telemetry", "machine")["days"], {})
        self.disk = 0  # The system started again and counts anew.
        self.step()
        self.assertEqual(self.c.need("telemetry", "machine")["days"], {})
        self.at -= 2 * STEP  # Somebody set the clock back. The counters go on.
        self.step()
        self.assertEqual(self.c.need("telemetry", "machine")["days"], {})
        self.step(disk=.5)
        self.assertEqual(list(self.c.need("telemetry", "machine")["days"].values()), [dict(worked=300, processor=0, host=0, memory=0, disk=150)])

    def test_another_machine_starts_anew(self):
        for _ in range(3):
            self.day(processor=.5)
        self.assertEqual(self.report()["state"], "short")
        with patch.object(machine_room.os, "cpu_count", lambda: 512):
            self.day()
            self.assertEqual((self.report()["state"], self.report()["days"]), ("unknown", 1))

    def test_nothing_is_written_without_work_and_only_a_week_is_kept(self):
        self.busy = False
        self.step()
        self.assertIsNone(self.c.get("telemetry", "machine"))
        for _ in range(12):
            self.day()
        self.assertEqual(len(self.c.need("telemetry", "machine")["days"]), 7)
        self.assertEqual(self.report()["days"], 7)
        self.at += DAY  # Without work nobody takes the oldest day off. It does not count all the same.
        self.assertEqual(self.report()["days"], 6)
        before = self.c.need("telemetry", "machine")["rev"]
        self.step()
        self.assertEqual(self.c.need("telemetry", "machine")["rev"], before)
        self.at += 30 * DAY
        self.assertEqual(self.report()["state"], "unknown")  # What was measured long ago says nothing about today.

    def test_the_service_measures_by_itself_and_health_says_it(self):
        self.real = True
        running = dict(state="running", project="shop", verifier="x")
        self.c.put("attempt", "s", dict(state="active", ticket="t", direct_checks=dict(one="run")))
        with patch.object(ops_health, "now", lambda: self.at), patch("core.now", lambda: self.at), patch.object(work, "now", lambda: self.at):
            for _ in range(3):
                start = self.at
                for _ in range(5):
                    self.c.put("proof", "one", running)
                    self.at += STEP
                    self.disk += STEP * .5
                    self.show()
                    job = f"scheduler-{self.at}"
                    for stage in ("expected", "started", "empty"):
                        self.c.call("schedule.record", dict(id=job, stage=stage, time=self.at, **({"due": self.at} if stage == "expected" else {})))
                self.assertEqual(self.c.db.execute("select id from events where kind='telemetry' order by seq desc").fetchone()[0], "scheduler")
                before = self.c.need("telemetry", "machine")["rev"]
                for later in (1, STEP - 2, 1):  # Rounds come every few seconds. Only every five minutes one measures.
                    self.at += later
                    job = f"scheduler-{self.at}"
                    self.c.put("proof", "one", running)
                    for stage in ("expected", "started", "empty"):
                        self.c.call("schedule.record", dict(id=job, stage=stage, time=self.at, **({"due": self.at} if stage == "expected" else {})))
                    self.assertEqual(self.c.need("telemetry", "machine")["rev"], before + (self.at - start == 6 * STEP))
                self.at = start + DAY
            self.at -= DAY - 5 * STEP
            self.c.delete("attempt", "s")
            health = self.c.call("health", {})
        self.assertEqual([(x["what"], x["days"]) for x in health["machine"]["short"]], [("disk", 3)], health["machine"])
        self.assertNotIn("machine", json.dumps(health["alerts"]))  # An alert would hold up updates.

    def test_work_here_is_a_check_or_a_session_that_runs_by_itself_on_this_machine(self):
        at, here = machine_room.now(), dict(state="active", worker="local", automatic=True, driver=os.getpid(), ticket="t", started=0)
        self.real, check = True, dict(state="running")
        waits = dict(here, automatic=False)  # Nothing runs for it, except a check if there is one.
        for row, proof, busy in ((here, None, True), (dict(here, place="other"), None, False), (dict(here, worker="far"), None, False),
                                 (waits, None, False), (dict(here, state="completed"), None, False),
                                 (waits, check, True), (waits, dict(check, place="other"), False), (waits, dict(state="passed"), False),
                                 (dict(here, place="other"), check, True), (dict(here, worker="far"), check, True),
                                 (dict(waits, state="completed"), check, False)):
            for bound in ("ticket", "session"):
                with self.subTest(row=row, proof=proof, bound=bound), patch("core.now", lambda: at):
                    self.c.put("ticket", "t", dict(candidate="c") if bound == "ticket" else {})
                    self.c.put("attempt", "one", row if bound == "ticket" else dict(row, direct_checks=dict(c="run")))
                    if proof:
                        self.c.put("proof", "c", proof)
                    self.assertEqual(work.busy_here(self.c, at), busy)
                    self.assertFalse(proof and work.busy_here(self.c, at + 600) and not work.working(row))  # Its owner is gone.
                    for kind, key in (("proof", "c"), ("attempt", "one"), ("ticket", "t")):
                        self.c.delete(kind, key)

    def test_the_owner_sees_it_once(self):
        import console_view

        view = dict(now=0, instance=dict(uuid="1" * 32, autonomous=True, slots=2), queue=[], tickets={}, attempts=[], questions=[],
                    alerts=[], events=[])
        say = "Work waited for the disk on 6 of 7 days, about 40 minutes a day."
        self.assertEqual(" ".join(console_view.lines(dict(view, short=[say]), 200)).count(say), 1)
        self.assertNotIn("waited", " ".join(console_view.lines(view, 200)))

    def test_fewer_tickets_at_once_is_only_offered_when_there_are_several(self):
        for slots in (1, 3):
            self.c.put("system", "instance", dict(self.c.need("system", "instance"), slots=slots))
            self.assertEqual(any("fewer tickets" in x for x in machine_room.options(self.c, "processor")), slots > 1)


    def service(self, kind):
        """This factory runs as a service of a Mac. `kind` is what launchctl says about it, None that it says nothing."""
        asked = []

        def run(words, timeout, **_):
            self.assertLessEqual(timeout, 10)  # A launchctl that hangs must not hold up the controller.
            asked.append(words)
            if kind is None or isinstance(kind, Exception):
                raise kind or FileNotFoundError("launchctl")
            text = "gui/501/x = {\n\tstate = running\n\n" + f"\tspawn type = {kind}\n\tjetsam priority = 40\n" + "}\n"
            return SimpleNamespace(stdout=text, returncode=0) if kind else SimpleNamespace(stdout="", returncode=113)

        self.enterContext(patch.object(machine_room.sys, "platform", "darwin"))
        self.enterContext(patch.dict(os.environ, XPC_SERVICE_NAME="0"))  # As below the first process of a service.
        self.enterContext(patch.object(machine_room.subprocess, "run", run))
        return asked

    def test_a_service_that_macos_holds_back_is_named_at_once_with_the_remedy(self):
        label = "org.millwright." + hashlib.sha256(str(self.c.home.resolve()).encode()).hexdigest()[:16]
        for kind in ("daemon (3)", "background (5)", "adaptive (6)"):
            with self.subTest(kind):
                asked = self.service(kind)
                found = self.report()
                self.assertEqual(asked, [["launchctl", "print", f"gui/{os.getuid()}/{label}"]])
                row, = found["short"]
                self.assertEqual((found["state"], row["what"]), ("short", "service"))
                self.assertIn("less processor time", row["say"])
                self.assertIn("millwright provision once", row["options"][0])
                with patch.object(machine_room, "now", lambda: self.at):
                    self.assertEqual(machine_room.pointer(self.c)["machine"]["say"], [row["say"]])

    def test_a_service_without_the_limit_is_not_named_and_no_answer_is_not_hidden(self):
        for kind, runs in (("interactive (4)", "free"), ("", "unknown"), (None, "unknown"), (subprocess.TimeoutExpired("launchctl", 5), "unknown")):
            with self.subTest(str(kind)):
                self.service(kind)
                self.assertEqual(("short" in self.report(), self.report()["service"]), (False, dict(runs=runs)))
        asked = self.service("daemon (3)")
        with patch.object(machine_room.sys, "platform", "linux"):  # Nobody is asked, and nothing is said about it.
            self.assertEqual((set(self.report()) & {"short", "service"}, asked), (set(), []))

    def test_the_notice_ends_with_the_limit_even_when_no_work_follows(self):
        self.service("daemon (3)")
        self.assertIn("short", self.report())  # Also before anything has worked here.
        self.service("interactive (4)")
        self.assertNotIn("short", self.report())
        self.assertEqual(self.c.get("telemetry", "machine"), None)

    def test_what_came_of_the_renewal_is_told(self):
        place = self.root / "site/versions/x"
        folder = self.root / "site/service-renewal"
        for path in (place, folder):
            path.mkdir(parents=True)
        self.service("daemon (3)")
        self.assertEqual(self.report()["service"], dict(runs="limited"))
        row = dict(label=machine_room.label(self.c.home), home="/private", since=5, at=7, reason="a ticket is being worked on")
        with patch.object(machine_room, "ROOT", place):
            for state, told in (("waiting", "Nothing now"), ("renewing", "Nothing now"), ("went_back", "provision once"), ("stopped", "provision once")):
                (folder / "state.json").write_text(json.dumps(dict(row, state=state)))
                found = self.report()
                self.assertEqual(found["service"], dict(runs="limited", renewal=dict(state=state, since=5, at=7, reason=row["reason"])))
                self.assertIn(told, found["short"][0]["options"][0])
            # Somebody paused the factory for it. That must not be forgotten.
            (folder / "state.json").write_text(json.dumps(dict(row, state="renewed", spawn="interactive")))
            self.assertEqual(self.report()["service"]["renewal"]["spawn"], "interactive")
            for paused, reason, said in ((False, None, False), (True, "storage", False), (True, "maintenance", True)):
                self.c.put("system", "instance", dict(self.c.need("system", "instance"), paused=paused, pause_reason=reason))
                self.assertEqual("still paused" in self.report()["service"].get("next", ""), said)
            (folder / "state.json").write_text(json.dumps(dict(row, state="waiting")))
            self.assertNotIn("next", self.report()["service"])
            for broken in ("", "[]", "{}", json.dumps(dict(row, state="other")), json.dumps(dict(row, state="waiting", at="x")), json.dumps(dict(row, state="waiting", label="x"))):
                (folder / "state.json").write_text(broken)
                self.assertEqual(self.report()["service"], dict(runs="limited"))


class Here(unittest.TestCase):
    def test_this_machine_shows_what_it_can(self):
        seen = machine_room.waits()
        self.assertLessEqual(set(seen), {"ran", "processor", "host", "memory", "disk"} if sys.platform == "linux" else {"share"})
        self.assertTrue(all(value >= 0 for value in seen.values()), seen)
        if sys.platform == "linux" and Path("/proc/schedstat").exists():
            self.assertIn("processor", seen)

    def test_the_limit_is_seen_from_where_the_controller_runs(self):
        """Below a service, two processes down and without its environment, as the supervisor starts the controller. On a Mac
        with a real throwaway service. Elsewhere launchctl is a stand-in."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        home = root / ("home-" + uuid.uuid4().hex)
        home.mkdir()
        label = "org.millwright." + hashlib.sha256(str(home).encode()).hexdigest()[:16]
        engine = str(Path(machine_room.__file__).parent)
        code = f"import os, sys; sys.path.insert(0, {engine!r}); import machine_room; from pathlib import Path; "
        code += "{} print(os.environ.get('XPC_SERVICE_NAME', '0'), machine_room.service(Path({!r})))"
        domain = f"gui/{os.getuid()}"
        mac = sys.platform == "darwin" and not subprocess.run(["launchctl", "print", domain], capture_output=True).returncode
        self.addCleanup(lambda: mac and subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], capture_output=True))
        for kind, expected in ((None, "limited"), ("Interactive", "free")):
            with self.subTest(expected):
                out = root / (expected + ".out")
                inner = [sys.executable, "-B", "-c", code.format("" if mac else "machine_room.sys.platform = 'darwin';", str(home))]
                middle = [sys.executable, "-B", "-c", f"import subprocess; subprocess.run({inner!r})"]
                outer = [sys.executable, "-B", "-c", f"import subprocess; subprocess.run({middle!r}, stdout=open({str(out) + '.new'!r}, 'w')); "
                                                     f"import os; os.rename({str(out) + '.new'!r}, {str(out)!r})"]
                if mac:
                    unit = root / (expected + ".plist")
                    unit.write_bytes(plistlib.dumps(dict(Label=label, ProgramArguments=outer, RunAtLoad=True, **({"ProcessType": kind} if kind else {}))))
                    subprocess.run(["launchctl", "bootstrap", domain, str(unit)], check=True)
                else:
                    (root / "launchctl").write_text(f"#!/bin/sh\ntest \"$2\" = {domain}/{label} || exit 113\necho '\tspawn type = {(kind or 'daemon').lower()} (3)'\n")
                    (root / "launchctl").chmod(0o755)
                    subprocess.run(outer, check=True, env=dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", XPC_SERVICE_NAME="0"))
                until = time.monotonic() + 120
                while not out.exists() and time.monotonic() < until:
                    time.sleep(.1)
                self.assertEqual(out.read_text().split(), ["0", expected])
                if mac:
                    subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], check=True)
                    while not subprocess.run(["launchctl", "print", f"{domain}/{label}"], capture_output=True).returncode and time.monotonic() < until:
                        time.sleep(.1)


def load_tests(*_):
    return unittest.TestSuite(case(name) for case in (Room, Here) for name in vars(case) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
