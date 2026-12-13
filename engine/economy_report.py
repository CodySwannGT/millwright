"""Replay original and affected release artifacts using independent rendered checks."""

import io
import json
import os
import tarfile

from core import digest, require, uid
from delivery_checks import cmd

CHECK = """
const {chromium}=require(process.argv[1]);
(async()=>{
 const browser=await chromium.launch({chromiumSandbox:true,args:['--disable-background-networking','--host-resolver-rules=MAP * ~NOTFOUND']});
 const html=require('fs').readFileSync(0,'utf-8'), outputs={};
 try {
  for(const colorScheme of ['light','dark']){
   const c=await browser.newContext({javaScriptEnabled:false,offline:true,serviceWorkers:'block',colorScheme});
   await c.route('**/*',r=>r.abort());
   const p=await c.newPage();
   await p.setContent(html);
   const button=p.locator('button.sign-in');
   outputs[colorScheme]={classFound:await button.count()===1,background:await button.evaluate(e=>getComputedStyle(e).backgroundColor,{},{timeout:2000})};
   await c.close();
  }
  console.log(JSON.stringify(outputs));
 } finally {await browser.close()}
})().catch(err=>{console.error(err);process.exitCode=1});
"""


def measure(c, r):
    with tarfile.open(fileobj=io.BytesIO(c.read(r["manifest"]["artifact"]))) as f:
        html = f.extractfile("app/index.html").read()
    env = {
        k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "PLAYWRIGHT_BROWSERS_PATH") if k in os.environ
    }
    code, res = cmd(
        "node", "-e", CHECK, str(c.root / "node_modules/playwright"), stdin=html, env=env, timeout=20
    )
    return dict(
        release=r["id"],
        ticket=r["manifest"]["ticket"],
        artifact=r["manifest"]["artifact"],
        evidence=r["manifest"]["evidence"],
        render=json.loads(res),
    )


def report(c, a):
    pid = a["project"]
    releases = [r for r in c.all("release") if r["project"] == pid and r["state"] in ("retired", "active")]
    require(a["theme"] in ("light", "dark") and a["expected"].startswith("rgb("), "invalid_design")
    if a["surface"] not in ("login", "sign-in", "sign in"):
        return c.put("followup", uid(), dict(project=pid, state="unlinked", surface=a["surface"]))
    affected = [r for r in releases if not a.get("current") or r["id"] == a["current"]]
    initial = [r for r in releases if not a.get("first") or r["id"] == a["first"]]
    require(initial and affected, "missing_history")
    first = initial[0]
    current = affected[-1]
    intent = a.get("intent", "defect")
    key = digest([pid, first["id"], current["id"], a["theme"], a["expected"], intent])
    if c.get("followup", key):
        c.event("duplicate_report", key, dict(surface=a["surface"]))
        return c.need("followup", key)
    original = measure(c, first)
    actual = original if first == current else measure(c, current)
    col = lambda r: r["render"][a["theme"]]["background"]
    origin = c.need("ticket", original["ticket"])
    if intent == "preference":
        state = "new_intent"
    elif col(original) != a["expected"]:
        state = "incomplete" if col(actual) != a["expected"] else "corrected"
    else:
        state = "regression" if col(actual) != a["expected"] else "not_reproduced"
    if state in ("incomplete", "corrected"):
        c.put(
            "correction",
            origin["id"],
            dict(
                project=pid,
                report=key,
                original=original,
                failure="rendered background differs from requested design",
                detector="class presence does not prove color",
            ),
        )
    policy = c.need("project", pid)["policy"]
    themes = a.get("themes", policy.get("themes", []))
    conflict = set(policy.get("protected_themes", [])) & set(themes)
    clarification = state == "new_intent" and (not themes or bool(conflict))
    target = themes if state == "new_intent" else [a["theme"]]
    follow = None
    if state in ("incomplete", "regression", "new_intent"):
        follow = c.call(
            "ticket.submit",
            dict(
                project=pid,
                scope=["app/index.html"],
                source=key,
                title="Apply sign-in design " + a["expected"],
                authorized=False,
                acceptance=["Rendered " + theme + " sign-in " + a["expected"] for theme in target],
            ),
        )
    return c.put(
        "followup",
        key,
        dict(
            project=pid,
            surface="sign-in",
            state=state,
            theme=a["theme"],
            expected=a["expected"],
            original=original,
            current=actual,
            acceptance=origin["acceptance"],
            ticket=follow and follow["id"],
            clarification=clarification,
            themes=target,
            conflict=sorted(conflict),
        ),
    )
