"""Replay original and affected release artifacts using independent rendered checks."""

import io
import json
import os
import re
import tarfile
from pathlib import PurePosixPath

from core import Error, digest, require, uid
from delivery_checks import cmd

CHECK = """
let stage='launch', failed=false;
// On Linux, D-Bus messages that arrive while the browser starts can crash it. Starting containers sends such messages.
// It also tries every graphics driver of the machine, and a faulty one can hold it up. It draws with its own, which it names here itself.
const env=process.platform==='linux' ? {...process.env,DBUS_SESSION_BUS_ADDRESS:'disabled:',DBUS_SYSTEM_BUS_ADDRESS:'disabled:',VK_ICD_FILENAMES:'/nonexistent'} : process.env;
function crash(error){
 // Only the name of a known signal leaves the browser's log. A browser stopped for taking too long did not crash.
 if(error?.name==='TimeoutError') return;
 const [,number,name]=/Received signal (\\d+)|signal=(SIG[A-Z]+)/.exec(String(error?.message)) || [];
 const known=Object.entries(require('os').constants.signals).find(([key,value])=>key===name || value===Number(number));
 // Playwright itself kills a browser that it gives up on, so SIGKILL does not tell who did it.
 return known && known[0]!=='SIGKILL' && 'crash '+known[0];
}
function fail(error){
 if(failed) return; // Preserve the first failure even if browser cleanup also fails.
 failed=true;
 process.exitCode=1;
 const reason=stage==='launch' && crash(error) || (error?.name==='TimeoutError' ? 'timeout' : 'error');
 process.stdout.write('Browser replay '+reason+' at '+stage);
}
(async()=>{
 const {chromium}=require(process.argv[1]);
 const browser=await chromium.launch({env,chromiumSandbox:true,args:['--disable-background-networking','--host-resolver-rules=MAP * ~NOTFOUND']});
 const outputs={};
 try {
  stage='input';
  const {html,selector,property}=JSON.parse(require('fs').readFileSync(0,'utf-8'));
  for(const colorScheme of ['light','dark']){
   stage=colorScheme+'.context';
   const c=await browser.newContext({javaScriptEnabled:false,offline:true,serviceWorkers:'block',colorScheme});
   await c.route('**/*',r=>r.abort());
   const p=await c.newPage();
   stage=colorScheme+'.content';
   await p.setContent(html);
   stage=colorScheme+'.selection';
   // Sample once. The count and style must describe the same selection, even on a busy renderer.
   outputs[colorScheme]=await p.locator(selector).evaluateAll((nodes,key)=>({
     count:nodes.length,
     value:nodes.length===1 ? getComputedStyle(nodes[0]).getPropertyValue(key) : null
   }),property);
   stage=colorScheme+'.close';
   await c.close();
  }
 } catch(error) {fail(error)}
 finally {stage='close'; await browser.close()}
 if(!failed) console.log(JSON.stringify(outputs));
})().catch(fail);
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
    # A browser or Node warning is diagnostic output. Only a successful probe's stdout
    # can attest to a rendering. Never include page contents or raw stderr in an error.
    diagnostics = {}
    code, res = cmd(
        "node", "-e", CHECK, str(c.root / "node_modules/playwright"), stdin=probe, env=env,
        timeout=20, check=False, diagnostics=diagnostics,
    )
    if code:
        # The driver emits one fixed label on failure. Never forward a partial label or extra output.
        if code == 1 and re.fullmatch(
            r"Browser replay (error|timeout|crash SIG[A-Z]{2,8}(?= at launch$)) at (launch|input|close|(?:light|dark)\.(?:context|content|selection|close))", res
        ):
            raise Error("executor_failed", res)
        raise Error("executor_failed", f"Browser replay exited with status {code}")

    def distinct(items):
        row = dict(items)
        require(len(row) == len(items), "invalid_sample")
        return row

    try:
        render = json.loads(res, object_pairs_hook=distinct)
    except (ValueError, RecursionError):
        raise Error("invalid_sample", "Browser replay returned invalid JSON") from None
    require(isinstance(render, dict) and set(render) == {"light", "dark"}, "invalid_sample")
    for row in render.values():
        require(isinstance(row, dict) and set(row) == {"count", "value"}
                and type(row["count"]) is int and row["count"] >= 0
                and (isinstance(row["value"], str) if row["count"] == 1 else row["value"] is None),
                "invalid_sample")
    require(all(v["count"] == 1 and v["value"] for v in render.values()), "unavailable_surface")
    return dict(
        binding=binding,
        release=r["id"],
        ticket=r["manifest"]["ticket"],
        artifact=r["manifest"]["artifact"],
        evidence=r["manifest"]["evidence"],
        render=render,
        **({"stderr": diagnostics} if diagnostics else {}),
    )


def _applies(rule, binding):
    # The design driver checks the managed index, never arbitrary replay paths.
    return (binding["path"] == "app/index.html" and rule.get("selector") == binding["selector"]
            and rule.get("property") == binding["property"])


def _detector(proof, manifest, binding, theme, expected, rules):
    """Explain a reproduced mismatch using the original release's browser observations."""
    data = dict(theme=theme, expected=expected)

    def result(kind, message):
        return dict(detector=message, detection=dict(data, kind=kind))

    unknown = result("unconfirmed", "original design check unavailable or inconsistent")
    if not proof or proof.get("passed") is not True:
        return unknown
    if any(not manifest.get(k) or proof.get(k) != manifest[k] for k in ("run", "verifier", "evidence")):
        return unknown
    source = proof.get("manifest")
    if not isinstance(source, dict) or any(
        not manifest.get(k) or source.get(k) != manifest[k] for k in ("artifact", "ticket", "project", "candidate")
    ):
        return unknown
    try:
        screens = proof["integrated"]["ui"]["evidence"]
        screen, = [row for row in screens if row["colorScheme"] == theme]
        checks = screen["themeChecks"]
        # A declaration alone does not establish that an assertion ran.
        if checks != [dict(selector=r["selector"], property=r["property"], value=r[theme]) for r in rules]:
            return unknown
    except (KeyError, TypeError, ValueError):
        return unknown
    data["run"] = manifest["run"]
    values = [row["value"] for row in checks if _applies(row, binding)]
    if not values:
        return result("missing_assertion", "acceptance absent from executable design assertions")
    if len(values) != 1 or not isinstance(values[0], str):
        return unknown
    data.update(checked=values[0], declared=values[0])
    if values[0] != expected:
        return result("conflicting_assertion", "checked design value differs from requested value")
    return result("replay_difference", "original browser check and artifact replay disagree")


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
    if not initial or not affected:
        return c.put("followup", uid(), dict(project=pid, state="history_unavailable", surface=surface,
                                             missing="original" if not initial else "affected", clarification=True))
    # Only an explicit commitment may correct a historical success. A caller
    # can report what they expected but cannot create a past obligation.
    def commitment(release):
        ticket = c.need("ticket", release["manifest"]["ticket"])
        exact = "Rendered " + " ".join([a["theme"], surface, binding["property"], a["expected"]])
        return exact in ticket["acceptance"] or any(
            _applies(spec, binding) and spec.get(a["theme"]) == a["expected"]
            for spec in ticket.get("design", [])
        )

    current = affected[-1] if a.get("current") else next((r for r in affected if r["state"] == "active"), affected[-1])
    # An older client cannot have received a later commitment. Follow the
    # actual deployment ancestry, not mutable release row order.
    by_id = {r["id"]: r for r in releases}
    ancestry = set()
    cursor = current
    while cursor and cursor["id"] not in ancestry:
        ancestry.add(cursor["id"])
        cursor = by_id.get(cursor["manifest"].get("previous"))
    if a.get("first") and a["first"] not in ancestry:
        return c.put("followup", uid(), dict(project=pid, state="unlinked", surface=surface,
                                             reason="unrelated_release"))
    candidates = [r for r in initial if r["id"] in ancestry and commitment(r)]
    if not a.get("first") and len(candidates) > 1 and a.get("intent") != "preference":
        return c.put("followup", uid(), dict(project=pid, state="ambiguous", surface=surface,
                                             candidates=[r["id"] for r in candidates], clarification=True))
    first = candidates[0] if candidates else (initial[0] if a.get("first") else current)
    intent = a.get("intent", "defect")
    themes = a.get("themes", policy.get("themes", [])) if intent == "preference" else [a["theme"]]
    require(isinstance(themes, list) and all(v in ("light", "dark") for v in themes), "invalid_design")
    target = [v for v in ("light", "dark") if v in themes]
    key = digest([pid, project["rev"], surface, binding, first["id"], current["id"], a["theme"],
                  a["expected"], intent, target])
    if c.get("followup", key):
        c.event("duplicate_report", key, dict(surface=a["surface"]))
        return c.need("followup", key)
    try:
        actual = measure(c, current, binding)
        original = actual if first == current else measure(c, first, binding)
    except Error as err:
        if err.code not in ("missing_artifact", "unavailable_surface"):
            raise
        return c.put("followup", key, dict(project=pid, surface=surface, state="history_unavailable",
                                           reason=err.code, first=first["id"], affected=current["id"],
                                           clarification=True))
    col = lambda r: r["render"][a["theme"]]["value"]
    origin = c.need("ticket", original["ticket"])
    if intent == "preference":
        state = "new_intent"
    elif not commitment(first) and (col(original) != a["expected"] or col(actual) != a["expected"]):
        state = "unconfirmed_commitment"
    elif first != current and col(actual) != a["expected"] and any(
        _applies(rule, binding) and rule.get(a["theme"]) == col(actual)
        for rule in c.need("ticket", actual["ticket"]).get("design", [])
    ):
        state = "superseded_intent"
    elif col(original) != a["expected"]:
        state = "incomplete" if col(actual) != a["expected"] else "corrected"
    else:
        state = "regression" if col(actual) != a["expected"] else "not_reproduced"
    if state in ("incomplete", "corrected"):
        manifest = first["manifest"]
        proof = c.get("verification", manifest["run"]) if manifest.get("run") else None
        c.put(
            "correction",
            origin["id"],
            dict(
                project=pid,
                report=key,
                original=original,
                failure="rendered " + binding["property"] + " differs from requested design",
                evidence=manifest["evidence"],
                declared=origin.get("design", []),
                **_detector(proof, manifest, binding, a["theme"], a["expected"], origin.get("design", [])),
            ),
        )
    conflict = set(policy.get("protected_themes", [])) & set(target)
    clarification = state == "unconfirmed_commitment" or (state == "new_intent" and (not target or bool(conflict)))
    follow = None
    if state in ("incomplete", "regression", "new_intent") and not clarification:
        values = {theme: a["expected"] if theme in target else actual["render"][theme]["value"]
                  for theme in ("light", "dark")}
        design = [dict(selector=binding["selector"], property=binding["property"], **values)] \
            if binding["path"] == "app/index.html" else []
        follow = c.call(
            "ticket.submit",
            dict(
                project=pid,
                scope=[binding["path"]],
                source=key,
                design=design,
                verification={"Rendered " + theme + " " + surface + " " + binding["property"] + " " + value:
                              ["browser"] for theme, value in values.items()} if design else {},
                title="Apply " + surface + " design " + a["expected"],
                authorized=False,
                acceptance=["Rendered " + theme + " " + surface + " " + binding["property"] + " " + value
                            for theme, value in values.items()],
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
