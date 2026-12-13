"""Operator-facing exercises. Requires Docker and Playwright. All inference is offline."""
import time
import unittest
from helper import Factory


def pairs(old=(1,1.2),new=(1.8,),broken=False):
    result=[]
    for case in range(5):
        for i in range(2):
            def arm(expenses):
                return dict(inputs=str(case),budget=10,attempts=expenses,accepted=True,
                            regression=False,guardrails=True)
            result.append(dict(case=str(case),repeat=i,old=arm(old),new=arm(new),held_out=True,instrument=True))
    result[-1]["new"]["regression"]=broken
    return result


class Economy(unittest.TestCase):
    def setUp(self):
        self.f=f=Factory()
        self.addCleanup(f.close)
        self.p=f("project.create",id="lab",policy={"themes":["light","dark"]})

    def intent(self,title,**kw):
        return self.f("ticket.submit",project="lab",title=title,scope=["app/**"],
            acceptance=[title],authorized=True,**kw)

    def run_change(self,title,patch,**kw):
        f=self.f
        t=self.intent(title,edits=[patch+".patch"],**kw)
        t=f("run",ticket=t["id"])
        if t["state"] not in ("completed","observing"):
            self.fail(f("check.show",candidate=t["candidate"]))
        return t

    def test_budgets(self):
        f=self.f
        t=self.intent("unknown model",mandatory=True,model="unavailable")
        self.assertEqual(f.fail("claim",ticket=t["id"]),"no_eligible_profile")
        t=self.intent("quota",budget={"quota":0})
        self.assertEqual(f.fail("claim",ticket=t["id"]),"budget_exhausted")
        f("cost.policy",id="factory",mode="adaptive",reserve_disk=1<<56)
        t=self.intent("competing resource")
        self.assertEqual(f.fail("claim",ticket=t["id"]),"storage_pressure")

    def test_accounting(self):
        f=self.f
        quote=f("quote",title="Expand trial",project="lab")
        self.assertEqual(quote["status"],"unpriced")
        self.assertFalse(f("status")["queue"])
        rates={"patch":dict(input=2,output=10,read=1,date="2026-01-01",source="synthetic")}
        f("cost.policy",id="factory",prices=rates,estimator=False)
        t=self.intent("Quote 998 boundaries",dependencies=[])
        attempt=f("claim",ticket=t["id"])
        f("ticket.cancel",ticket=t["id"],expected=2,reason="termination test")
        self.assertTrue(f("cost.results",ticket=t["id"])["unknown"])
        def receipt(key,**usage):
            return f("cost.usage",attempt=attempt["id"],source=key,usage=usage)
        receipt("child",included_in="final",input=2000,output=1500)
        receipt("progress",sequence=1,input=100,output=20)
        usage=dict(sequence=2,input=7_000_000,output=550_000,cash=0,fee=.5)
        receipt("final",**usage)
        receipt("final",**usage)
        res=f("cost.results",ticket=t["id"])
        self.assertEqual(res["measured_subtotal"],19.5)
        self.assertEqual(res["tallies"]["cash"],0)
        self.assertEqual(res["tallies"]["fee"],.5)
        receipt("second",sequence=3,input=7_000_000,read=1_000_000,includes_read=True,output=550_000)
        self.assertEqual(f("cost.results",ticket=t["id"])["measured_subtotal"],18.5)
        receipt("changed",model="unpriced",input=1000,output=100)
        self.assertIn(attempt["id"],f("cost.results",ticket=t["id"])["unknown"])

    def test_capacity(self):
        f=self.f
        f("capacity.set",id="jobs",project="lab",floor=1,max=2,rate=8,startup=3,cooldown=60)
        self.assertEqual(f("capacity.sample",id="jobs")["current"],1)
        self.assertEqual(f("capacity.sample",id="jobs",arrival=20,saturation=.9,healthy=True)["action"],"admission_control")
        self.assertEqual(f("capacity.sample",id="jobs",arrival=2,saturation=.5,healthy=True,
                           remaining=200,deadline=int(time.time())+10)["current"],2)
        self.assertEqual(f("capacity.sample",id="jobs",arrival=0,saturation=.1,healthy=True)["action"],"cooldown")
        self.assertEqual(f("capacity.sample",id="jobs",healthy=False)["current"],1)

    def define(self):
        return self.f("objective.set",id="visits",project="lab",metric="completion",cohort="new",source="ledger",
               baseline=.1,window=0,min_sample=2,denominator="capacity",guardrails={"complaint":0},
               privacy="pseudonymous",stop="complaint",weighted=True,
               grant=dict(investigate=True,change=True,expose=True,adopt=True,trials=2,max_percent=50,
                  scope=["app/**"],minimum=.05,parameters={"threshold":[12,24]},until=int(time.time())+3600,proactive=True))

    def record(self, *items):
        events=[dict(id=kind+str(who),kind=kind,subject=str(who),source="ledger",cohort="new",
                     at=int(time.time())-10,release="v2") for kind,who in items]
        return self.f("objective.record",id="visits",revision=1,events=events+events)

    def test_j6_trials(self):
        f=self.f
        self.define()
        self.assertEqual(f.fail("experiment.start",id="visits",revision=1,parameter="promise",value=10),"protected_commitment")
        self.assertEqual(f("learning.scan")["experiments"],2)
        x,y=f("list",kind="experiment")
        self.assertEqual(f("experiment.evaluate",id=x["id"],pairs=pairs(broken=True))["state"],"regression")
        trial=f("experiment.evaluate",id=y["id"],pairs=pairs())
        self.assertAlmostEqual(trial["result"]["totals"][1],18)
        self.assertAlmostEqual(trial["result"]["totals"][0],22)
        trial=f("experiment.expose",id=trial["id"],expected=trial["rev"],percent=5,cohort="new")
        row=self.record(("click",1),("eligible",1),("eligible",2),("completion",1))
        self.assertIsNone(row["estimate"])
        self.assertEqual(row["state"],"insufficient")
        row=self.record(("exposure",1),("exposure",2),("capacity",1),("capacity",2))
        self.assertEqual(row["estimate"],.5)
        trial=f("experiment.expose",id=trial["id"],expected=trial["rev"],percent=25,cohort="new")
        self.assertEqual(trial["state"],"adopted")
        row=self.record(("refund",1),("complaint",2))
        self.assertEqual(row["estimate"],0)
        self.assertEqual(f("record",kind="experiment",id=trial["id"])["state"],"withdrawn")
        t=self.intent("retest defaults",edits=["red.patch"])
        f("learning.add",id="retry",ticket=t["id"],instruction="Manually retry every request",case="after ack loss",profile="offline",due=1)
        self.assertEqual(f("learning.compare",kind="guidance",lesson="retry",ticket=t["id"],pairs=pairs())["verdict"],"unobserved")
        f("learning.scan")
        launched=f("run",ticket=t["id"],until="commit")
        f("ticket.cancel",ticket=t["id"],expected=launched["rev"],reason="check usage")
        for broken in (False,True):
            f("learning.compare",kind="guidance",lesson="retry",ticket=t["id"],pairs=pairs(broken=broken))
            self.assertEqual(f("record",kind="lesson",id="retry")["active"],broken)
        f("learning.compare",kind="route",ticket=t["id"],candidate="offline",pairs=pairs())
        drift=pairs()
        drift[0]["instrument"]=False
        self.assertEqual(f("learning.drift",ticket=t["id"],profile="offline",tool="1",pairs=drift)["verdict"],"unavailable")
        f("learning.drift",ticket=t["id"],profile="offline",tool="1",pairs=pairs(broken=True))
        follow=self.intent("frozen route")
        self.assertEqual(f.fail("claim",ticket=follow["id"]),"no_eligible_profile")
        f("learning.drift",ticket=t["id"],profile="offline",tool="2",pairs=pairs())
        f("claim",ticket=follow["id"])
        destination=Factory()
        self.addCleanup(destination.close)
        destination("project.create",id="upstream")
        self.assertEqual(f.fail("learning.propose",topic="timeout"),"sharing_denied")
        f("learning.sharing",enabled=True)
        self.assertEqual(f.fail("learning.propose",topic="timeout",private="sensitive"),"sharing_denied")
        proposal=f("learning.propose",topic="timeout")
        destination("learning.trust",**f("learning.identity"))
        one=destination("learning.receive",project="upstream",proposal=proposal)
        self.assertEqual(one,destination("learning.receive",project="upstream",proposal=proposal))
        self.assertEqual(one["state"],"untrusted")

    def test_j2_followup(self):
        f=self.f
        self.addCleanup(f,"release.stop",project="lab")
        first=self.run_change("Red sign-in button in both themes","copy")
        red="rgb(179, 38, 30)"
        report=dict(project="lab",theme="dark",expected=red,first=first["release"])
        issue=f("learning.report",surface="login",**report)
        self.assertEqual(issue["state"],"incomplete")
        self.assertEqual(issue,f("learning.report",surface="sign-in",**report))
        self.assertEqual(f("learning.report",surface="admin",**report)["state"],"unlinked")
        def design(color):
            return [dict(selector="button.sign-in",property="background-color",light=color,dark=color)]
        corrected=self.run_change("Repair dark override","red",design=design(red))
        self.assertEqual(f("learning.report",surface="login",current=corrected["release"],**report)["state"],"corrected")
        orange="rgb(161, 61, 0)"
        proposal=f("learning.report",project="lab",theme="light",surface="login",intent="preference",expected=orange)
        self.assertFalse(proposal["clarification"])
        self.assertEqual(proposal["themes"],["light","dark"])
        changed=self.run_change("Change login button to orange","red-to-orange",design=design(orange))
        self.assertEqual(changed["state"],"completed")
        self.assertEqual(f("learning.status",project="lab")["corrections"],1)

    def test_j4_replay(self):
        f=self.f
        self.addCleanup(f,"release.stop",project="lab")
        first=self.run_change("Appointment wording","copy")
        release=f("record",kind="release",id=first["release"])
        sha=release["manifest"]["pins"]["app"]
        t=self.intent("Batch stock lookups",edits=["checkout.patch"],scenario="checkout",canary=True)
        event=dict(ticket=t["id"],release=first["release"],revision=sha,count=800,size=40,queries=40,address="unsafe")
        incident=f("diagnostic.capture",**event)
        self.assertNotIn("address",incident)
        self.assertEqual(f("diagnostic.capture",**event),incident)
        t=f("run",ticket=t["id"],until="commit")
        candidate=f("record",kind="candidate",id=t["candidate"])
        arguments=dict(diagnostic=incident["id"],base=sha,candidate=candidate["pins"]["app"])
        result=f("reproduce",**arguments)
        self.assertEqual(result["state"],"verified_locally",result)
        self.assertEqual(f("reproduce",bundle=result["id"])["state"],"verified_locally")
        slot=f("record",kind="attempt",id=t["attempt"])
        t=f("run",ticket=t["id"],**{"continue":slot["fence"]})
        self.assertEqual(t["state"],"observing",t)
        self.assertEqual(f("release.observe",release=t["release"],event="unknown",samples=0)["state"],"paused")
        self.assertEqual(f("release.observe",release=t["release"],event="slow",samples=120,
                            errors=8,p95=200,duplicates=0,healthy=True)["state"],"withdrawn")
        self.assertEqual(f("record",kind="deployment",id="lab")["active"],first["release"])
        self.define()
        self.assertEqual(self.record(("eligible",1),("click",1))["state"],"insufficient")
