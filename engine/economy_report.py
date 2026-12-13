"""Replay original and affected release artifacts using independent rendered checks."""

import io
import json
import os
import tarfile
from pathlib import PurePosixPath

from core import digest, require, uid
from delivery_checks import cmd

CHECK = """
const {chromium}=require(process.argv[1]);
(async()=>{
 const browser=await chromium.launch({chromiumSandbox:true,args:['--disable-background-networking','--host-resolver-rules=MAP * ~NOTFOUND']});
 const {html,selector,property}=JSON.parse(require('fs').readFileSync(0,'utf-8')), outputs={};
 try {
  for(const colorScheme of ['light','dark']){
   const c=await browser.newContext({javaScriptEnabled:false,offline:true,serviceWorkers:'block',colorScheme});
   await c.route('**/*',r=>r.abort());
   const p=await c.newPage();
   await p.setContent(html);
   const node=p.locator(selector);
   const count=await node.count();
   outputs[colorScheme]={count,value:count===1 ? await node.evaluate((e,k)=>getComputedStyle(e).getPropertyValue(k),property,{timeout:2000}) : null};
   await c.close();
  }
  console.log(JSON.stringify(outputs));
 } finally {await browser.close()}
})().catch(err=>{console.error(err);process.exitCode=1});
"""


def measure(c, r, binding):
    with tarfile.open(fileobj=io.BytesIO(c.read(r["manifest"]["artifact"]))) as f:
        member = next((x for x in f if x.name == binding["path"] and x.isfile()), None)
        require(member and member.size <= 2**20, "unavailable_surface")
        html = f.extractfile(member).read().decode()
    probe = json.dumps(dict(html=html, selector=binding["selector"], property=binding["property"])).encode()
    env = {
        k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "PLAYWRIGHT_BROWSERS_PATH") if k in os.environ
    }
    code, res = cmd(
        "node", "-e", CHECK, str(c.root / "node_modules/playwright"), stdin=probe, env=env, timeout=20
    )
    render = json.loads(res)
    require(all(v["count"] == 1 and v["value"] for v in render.values()), "unavailable_surface")
    return dict(
        binding=binding,
        release=r["id"],
        ticket=r["manifest"]["ticket"],
        artifact=r["manifest"]["artifact"],
        evidence=r["manifest"]["evidence"],
        render=render,
    )


def report(c, a):
    pid = a["project"]
    releases = [r for r in c.all("release") if r["project"] == pid and r["state"] in ("retired", "active")]
    require(a["theme"] in ("light", "dark") and isinstance(a["expected"], str)
            and 0 < len(a["expected"]) <= 200, "invalid_design")
    project = c.need("project", pid)
    policy = project["policy"]
    surfaces = dict(policy.get("surfaces", {}))
    if policy.get("product"):
        surfaces.setdefault("sign-in", dict(path="app/index.html", selector="button.sign-in",
                                            property="background-color", aliases=["login", "sign in"]))
    choices = [(name, spec) for name, spec in surfaces.items()
               if a["surface"] in [name, *spec.get("aliases", [])]]
    if len(choices) != 1:
        return c.put("followup", uid(), dict(project=pid, state="unlinked" if not choices else "ambiguous",
                                             surface=a["surface"]))
    surface, binding = choices[0]
    path = PurePosixPath(binding["path"])
    require(not path.is_absolute() and ".." not in path.parts and path.suffix == ".html"
            and all(isinstance(binding[k], str) and 0 < len(binding[k]) <= 256
                    for k in ("selector", "property")), "invalid_design")
    require(a.get("audience", "public") == binding.get("audience", "public"), "wrong_audience")
    affected = [r for r in releases if not a.get("current") or r["id"] == a["current"]]
    initial = [r for r in releases if not a.get("first") or r["id"] == a["first"]]
    require(initial and affected, "missing_history")
    # Only an explicit commitment may correct a historical success. A caller
    # can report what they expected but cannot create a past obligation.
    def commitment(release):
        ticket = c.need("ticket", release["manifest"]["ticket"])
        exact = "Rendered " + " ".join([a["theme"], surface, binding["property"], a["expected"]])
        return exact in ticket["acceptance"] or any(
            spec.get("selector") == binding["selector"] and spec.get("property") == binding["property"]
            and spec.get(a["theme"]) == a["expected"] for spec in ticket.get("design", [])
        )

    current = affected[-1] if a.get("current") else next((r for r in affected if r["state"] == "active"), affected[-1])
    candidates = [r for r in initial if commitment(r)]
    if not a.get("first") and len(candidates) > 1 and a.get("intent") != "preference":
        return c.put("followup", uid(), dict(project=pid, state="ambiguous", surface=surface))
    first = candidates[0] if candidates else (initial[0] if a.get("first") else current)
    intent = a.get("intent", "defect")
    key = digest([pid, project["rev"], surface, binding, first["id"], current["id"], a["theme"], a["expected"], intent])
    if c.get("followup", key):
        c.event("duplicate_report", key, dict(surface=a["surface"]))
        return c.need("followup", key)
    original = measure(c, first, binding)
    actual = original if first == current else measure(c, current, binding)
    col = lambda r: r["render"][a["theme"]]["value"]
    origin = c.need("ticket", original["ticket"])
    if intent == "preference":
        state = "new_intent"
    elif not commitment(first) and (col(original) != a["expected"] or col(actual) != a["expected"]):
        state = "unconfirmed_commitment"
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
                failure="rendered " + binding["property"] + " differs from requested design",
                detector=("declared computed value disagrees with reproduced artifact"
                          if origin.get("design") else "acceptance absent from executable design assertions"),
                evidence=first["manifest"]["evidence"],
                declared=origin.get("design", []),
            ),
        )
    themes = a.get("themes", policy.get("themes", []))
    conflict = set(policy.get("protected_themes", [])) & set(themes)
    clarification = state == "unconfirmed_commitment" or (state == "new_intent" and (not themes or bool(conflict)))
    target = themes if state == "new_intent" else [a["theme"]]
    follow = None
    if state in ("incomplete", "regression", "new_intent"):
        follow = c.call(
            "ticket.submit",
            dict(
                project=pid,
                scope=[binding["path"]],
                source=key,
                title="Apply " + surface + " design " + a["expected"],
                authorized=False,
                acceptance=["Rendered " + theme + " " + surface + " " + binding["property"] + " " + a["expected"] for theme in target],
            ),
        )
    return c.put(
        "followup",
        key,
        dict(
            project=pid,
            surface=surface,
            audience=binding.get("audience", "public"),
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
