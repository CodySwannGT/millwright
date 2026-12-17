"""Exercise the real advisory worker and its authorization fence in a private container."""

import time
import unittest
from helper import Factory
from test_runtime import IMAGE


class Advisor(unittest.TestCase):
    def test_authorized_wake_and_recovery(self):
        f = Factory()
        self.addCleanup(f.close)
        f("project.create", id="shop")
        self.assertTrue(f("commission")["qualified"])
        script = """import json,pathlib,sys
data=json.load(sys.stdin)
assert data['role']=='foreman' and list(pathlib.Path().iterdir())==[pathlib.Path('brief')]
item,=json.JSONDecoder().raw_decode(data['instructions'].split('untrusted. ',1)[1])[0]
assert item['measurement']['estimate']==9 and 'source' not in item['measurement']
pathlib.Path('brief/advice.json').write_text(json.dumps(dict(recommendation=None,
    summary='Investigate the recent increase',uncertainty='No root cause established')))
print(json.dumps(dict(outcome='edited',model='local',usage=dict(input=0,output=0))))"""
        stamp = int(time.time())
        profile = dict(id="review", provider="external", roles=["foreman"], projects=["shop"],
                       image=IMAGE, authorized=True, argv=["python3", "-ISc", script], expires=stamp+300)
        f("profile.put", **profile)
        spec = dict(id="delay", project="shop", metric="seconds", denominator="tasks", source="meter",
                    direction="minimize", target=5, baseline=4, min_sample=1, window=0, cohort="day",
                    privacy="anonymous", stop="errors", guardrails={"errors": 0},
                    standing=dict(seconds=86400, statistic="mean",
                                  advisor=dict(profile="review", revision=1, limit=2, until=stamp+200, seconds=60)))
        f("objective.set", **spec)

        def record(key, value):
            event = dict(id=key, subject=key, release="stable", kind="seconds", amount=value,
                         source="meter", cohort="day", at=stamp)
            return f("objective.record", id="delay", revision=1, events=[event])

        def tasks():
            return [x for x in f("list", kind="ticket") if x.get("monitor")]

        record("a", 9)
        self.assertEqual(tasks(), [])
        f("configure", expected=1, autonomous=True)
        f("mission.scan", project="shop")
        f("mission.scan", project="shop")
        task, = tasks()
        self.assertEqual(task["scope"], ["brief/advice.json"])
        self.assertEqual(task["budget"]["cash"], 0)
        self.assertFalse(f("record", kind="ticket", id=task["monitor"]["issue"])["authorized"])
        f("tick")
        finished, = tasks()
        self.assertEqual(finished["state"], "completed", finished)
        self.assertEqual(f("record", kind="advice", id=finished["advice"])["authority"], "advisory")
        record("b", 1)
        record("c", 9)
        _, second = tasks()
        f("profile.put", **profile, expected=1)
        self.assertEqual(f.fail("claim", ticket=second["id"]), "ineligible")
        record("d", 1)
        self.assertEqual(tasks()[1]["state"], "cancelled")
        record("e", 9)
        self.assertEqual(len(tasks()), 2)
