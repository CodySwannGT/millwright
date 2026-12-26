"""Starting-state requirements for local verification. Planning never starts a runtime."""
import json
import re

from core import Error, canonical, digest, require, uid
import delivery_checks as checks
import delivery_environment as environments

CONTROL = "millwright.environment"
FAILURE = "environment_unavailable"


def validate(cfg):
    require(isinstance(cfg, dict) and not cfg.keys() - {
        "mode", "adapter", "schema", "seed", "counts", "requires"
    }, "invalid_environment_policy")
    needs = cfg.get("requires", [])
    require(cfg.get("mode", "automatic") in ("automatic", "required", "disabled")
            and isinstance(needs, list) and len(needs) <= 32
            and all(isinstance(s, str) and re.fullmatch("[a-z][a-z0-9_]{0,63}", s) for s in needs)
            and len(set(needs)) == len(needs) and not (needs and cfg.get("mode") == "disabled")
            and isinstance(cfg.get("adapter", "archive"), str) and cfg.get("adapter", "archive")
            and len(canonical(cfg).encode()) <= 65536, "invalid_environment_policy")
    if cfg.get("adapter") == "sqlite":
        tables = cfg.get("counts")
        require(isinstance(cfg.get("schema"), str) and cfg["schema"].strip()
                and isinstance(cfg.get("seed", ""), str) and isinstance(tables, dict) and tables
                and all(re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", k) and type(v) is int and v >= 0
                        for k, v in tables.items()), "invalid_environment_policy")
    else:
        require(not cfg.keys() & {"schema", "seed", "counts"}, "invalid_environment_policy")


def explicit(cfg):
    return cfg.get("mode") != "disabled" and bool(
        cfg.get("mode") == "required" or cfg.get("requires") or "adapter" in cfg)


def enroll(policy, prior=None):
    """Older controllers reject an unknown required executor. Keep that fence project-local."""
    require(isinstance(policy, dict), "invalid_environment_policy")
    import delivery_rollout
    delivery_rollout.enabled(policy)
    cfg = policy.get("environment", {})
    validate(cfg)
    for key in ("checks", "remote_checks"):
        if isinstance(policy.get(key), list):
            require(all(not isinstance(x, dict) or x.get("id") != CONTROL for x in policy[key]), "reserved_check")
    rules = policy.get("required", [])
    if isinstance(rules, list) and CONTROL in rules:
        require(prior and CONTROL in prior.get("required", []), "reserved_check")
    if explicit(cfg):
        require(isinstance(rules, list), "invalid_environment_policy")
        if CONTROL not in rules:
            return dict(policy, required=[*rules, CONTROL])
    elif isinstance(rules, list) and CONTROL in rules:
        return dict(policy, required=[r for r in rules if r != CONTROL])
    return policy


def contract(policy):
    cfg = policy.get("environment", {})
    try:
        validate(cfg)
    except Error:
        return dict(mode="invalid", active=True, missing=["valid_policy"], adapter="unknown")
    mode = cfg.get("mode", "automatic")
    product = bool(policy.get("product"))
    active = mode != "disabled" and bool(product or policy.get("prd_checks") or explicit(cfg))
    adapter = "orchard" if product else cfg.get("adapter", "archive")
    needs = sorted(cfg.get("requires", []))
    baseline = "empty" if "empty" in needs else "ready"
    missing = set(needs) - set(environments.capabilities(adapter, cfg, baseline))
    if active:
        if policy.get("image", checks.PYTHON) != checks.PYTHON:
            missing.add("qualified_image")
        if (product and cfg.get("adapter", "orchard") != "orchard"
                or not product and adapter not in ("archive", "sqlite")):
            missing.add("qualified_adapter")
        if policy.get("remote_checks") and (mode == "required" or not (
                product or policy.get("checks") or policy.get("prd_checks"))):
            missing.add("remote_attestation")
    return dict(mode=mode, active=active, adapter=adapter, requires=needs,
                baseline=baseline, missing=sorted(missing),
                scope="browser" if product else "local", remote="unverified" if policy.get("remote_checks") else None)


# Runs in the same sandbox as the protected command. Use isolated imports before
# loading project code, leave stdin for the journey and exec away the nonce.
START = environments.INSPECT + """
def inspect(expected, artifact):
    actual=observe(expected, 0)
    if (actual['uid']!=65534 or actual['interfaces']!=['lo'] or actual['artifact']!=artifact
            or {k:v['counts'] for k,v in actual['databases'].items()}!=expected):
        raise RuntimeError('unexpected starting state')
    return actual

nonce, artifact, data=sys.argv[1:4]
cfg=json.loads(data)
phase='source'
try:
    actual=inspect({},artifact)
    if cfg.get('adapter')=='sqlite':
        path=Path('/tmp/fixture.sqlite')
        empty=dict.fromkeys(cfg['counts'],0)
        def create():
            db=sqlite3.connect(path)
            try:
                db.executescript(cfg['schema'])
                if any(db.execute('SELECT count(*) FROM "'+key+'"').fetchone()[0] for key in empty):
                    raise RuntimeError('schema was not empty')
                if not cfg['empty']:
                    db.executescript(cfg.get('seed',''))
            finally:
                db.close()
            return inspect({'fixture.sqlite':empty if cfg['empty'] else cfg['counts']},artifact)
        # Compare independent creations including contents, not just table counts.
        phase='fixture'
        reference=create()
        path.unlink()
        actual=create()
        phase='repeat'
        if reference!=actual:
            raise RuntimeError('fixture changed on repeat')
except (sqlite3.Error, RuntimeError, OSError, tarfile.TarError):
    print(nonce+json.dumps(dict(failed=phase)),flush=True)
    sys.exit(1)
print(nonce+json.dumps(actual,sort_keys=True),flush=True)
os.execvp(sys.argv[4],sys.argv[4:])
"""


def wrap(artifact, policy, command, *, driver=False):
    spec = contract(policy)
    require(not spec["missing"], FAILURE)
    protect = spec["active"] and spec["adapter"] != "orchard"
    if driver:
        # The controller driver consumes this before forking or importing user code.
        command = [*command[:4], str(int(protect)), *command[4:]]
    if not protect:
        return command, None
    cfg = policy.get("environment", {})
    expected = artifact.name if re.fullmatch("[0-9a-f]{64}", artifact.name) else digest(artifact.read_bytes())
    nonce = "mw-baseline-" + uid() + ":"
    payload = canonical(dict(cfg, empty=spec["baseline"] == "empty"))
    tables = cfg.get("counts", {})
    if spec["baseline"] == "empty":
        tables = dict.fromkeys(tables, 0)
    databases = {"fixture.sqlite": tables} if tables else {}
    return ["/usr/local/bin/python3", "-ISBc", START, nonce, expected, payload, *command], (nonce, expected, databases)


def unwrap(token, text):
    if not token:
        return text, {}
    nonce, expected, databases = token
    # Docker may report host warnings on stderr before stdout. Preserve these
    # in the test log, and consume exactly one controller-issued observation.
    prefix, found, tail = text.partition(nonce)
    header, newline, output = tail.partition("\n")
    require(found and newline and (not prefix or prefix.endswith("\n")) and nonce not in output,
            FAILURE, "The protected starting-state probe did not finish.")
    try:
        observed = json.loads(header)
    except ValueError as exc:
        raise Error(FAILURE, "Invalid starting-state report.") from exc
    require(isinstance(observed, dict), FAILURE)
    if "failed" in observed:
        raise Error(FAILURE, {
            "source": "Verify the source archive, process count, user, network and temporary files.",
            "fixture": "Check SQLite schema, seed, table names, row counts and integrity.",
            "repeat": "Two independent fixture builds produced different contents.",
        }.get(observed["failed"], "Unexpected starting state."))
    # Require the same independent facts on receipt, including the empty set.
    rows = observed.get("databases")
    require(observed.get("artifact") == expected and observed.get("uid") == 65534
            and observed.get("interfaces") == ["lo"] and isinstance(rows, dict)
            and rows.keys() == databases.keys() and all(
                isinstance(row, dict) and canonical(row.get("counts")) == canonical(databases[name])
                and re.fullmatch("[0-9a-f]{64}", str(row.get("sha256"))) for name, row in rows.items()), FAILURE)
    return prefix + output, {"baseline": dict(observed, id=nonce, probe=digest(START))}


def browser(name, instance, artifact, policy):
    """Check the running synthetic service before the first journey."""
    spec = contract(policy)
    if not spec["active"]:
        return {}
    require(not spec["missing"] and spec["adapter"] == "orchard", FAILURE)
    target = dict(container=name, instance=instance, id=name, artifact=artifact.name,
                  plan=dict(image=checks.PYTHON, adapter="orchard", expected=environments.ORCHARD_COUNTS))
    try:
        actual = environments.observe(target, service_checked=True)
    except (Error, KeyError, ValueError, OSError, IndexError) as exc:
        raise Error(FAILURE, "The starting service could not be verified.") from exc
    return {"baseline": dict(actual, id=instance, probe=digest(environments.PROBE))}


def confirm_staging(proof, stage):
    """A new browser instance must start where the verified journey started."""
    spec = proof["plan"]["environment"]
    if spec["active"] and spec["adapter"] == "orchard":
        before = proof["integrated"]["baseline"]
        after = stage.get("baseline", {})
        require(after.get("id") and after["id"] != before["id"]
                and after == dict(before, id=after["id"]), FAILURE, "Staging starting state changed.")


def attach_commands(spec, policy):
    info = spec["environment"]
    if (info["active"] and not info["missing"] and not spec["commands"]
            and not spec["remote"] and policy.get("static_only") is True):
        # A path-only assertion never launches a runtime, so exercise the declared
        # baseline independently. This cannot stand in for a missing product check.
        code = "import os\nassert os.path.isfile('/input.tar')\nprint('baseline checked')"
        spec["commands"].append(dict(id=CONTROL, argv=["python3", "-ISc", code],
                                     cases=["baseline checked"]))


def observations(run):
    plan = run["plan"]
    if plan["environment"]["adapter"] == "orchard":
        return [run["integrated"]["baseline"]]
    commands = [cmd["id"] for cmd in plan["commands"]]
    records = run["tests"][:len(commands)]
    require([test["rule"] for test in records] == commands, FAILURE)
    for key, group in plan["prd_checks"].items():
        if not group["pending"]:
            cases = run["prd_reviews"][key]["observations"]
            require([test["case"] for test in cases] == [case["id"] for case in group["suite"]], FAILURE)
            records.extend(cases)
    if route := plan.get("execution"):
        for test in records:
            evidence = test.get("execution", {})
            require(evidence.get("decision") == digest(route) and evidence.get("clean") is True
                    and evidence.get("provider") == route["selected"]
                    and evidence.get("artifact") == test["baseline"]["artifact"], FAILURE)
    return [test.get("baseline") for test in records]


def receipt(run):
    items = observations(run)
    plan = run["plan"]
    spec = plan["environment"]
    probe = digest(environments.PROBE if spec["adapter"] == "orchard" else START)
    require(items and not spec["missing"] and all(
        item and item.get("probe") == probe and item.get("id") for item in items)
        and len({item["id"] for item in items}) == len(items)
        and all(item["databases"] == items[0]["databases"] for item in items), FAILURE)
    return canonical(dict(project=run["project"], candidate=run["candidate"], verifier=run["verifier"],
                          artifact=run["manifest"]["artifact"], policy=run["manifest"]["policy"],
                          key=run["key"], run=run["run"], plan=spec, execution=plan.get("execution"),
                          observations=items)).encode()


def seal(c, run):
    info = run["plan"]["environment"]
    record = dict(info)
    if info["active"]:
        record["receipt"] = c.blob(receipt(run))
        run["evidence"].append(record["receipt"])
    run["manifest"]["environment"] = record


def confirm(c, run, expected):
    if not expected["active"]:
        return
    info = run["manifest"].get("environment", {})
    ref = info.get("receipt")
    require(ref and ref in run["evidence"] and info == dict(expected, receipt=ref)
            and run["plan"]["drivers"] == checks.driver_digest()
            and run["plan"].get("environment") == expected and c.read(ref) == receipt(run), FAILURE)


def record(c, run, policy):
    if not run["plan"]["environment"]["active"]:
        return
    if run.get("reason") == FAILURE or run["passed"]:
        c.put("environment_observation", run["project"],
              dict(project=run["project"], run=run["run"], candidate=run["candidate"],
                   policy=digest(policy), passed=run["passed"]))


def failed(c, project):
    observation = c.get("environment_observation", project["id"])
    return (observation and not observation["passed"]
            and observation["policy"] == digest(project["policy"]))


def assess(c, project):
    """A plan describes a possibility. Only the current integrated proof can establish it."""
    import delivery
    import execution
    import knowledge
    from readiness_operations import result

    policy = project["policy"]
    info = contract(policy)
    if info["mode"] == "disabled":
        return result("restricted", "environment_disabled", "none",
                      "No starting state certified. Keep all existing sandbox and verification limits.", **info)
    if not info["active"]:
        return result("restricted", "environment_not_requested", "none",
                      "No local fixture declared. Identify any stateful journeys before relying on them.", **info)
    if info["missing"]:
        return result("blocked", FAILURE, "agent",
                      "Inspect environment.plan. Propose a qualified disposable adapter for the missing requirements.",
                      **info)
    route = execution.resolve(c, project)
    if route and not route["selected"]:
        return result("blocked", "environment_executor_missing", "agent",
                      "Inspect execution.plan and propose a qualified worker within the current limits.", **info)
    if failed(c, project):
        return result("blocked", "environment_failed", "agent",
                      "Inspect the starting-state failure, repair the fixture and run check.run with fresh=true.",
                      **info)
    binding = c.get("verified", project["id"], {})
    if binding:
        try:
            proof = c.need("verification", binding["verification"])
            manifest = proof["manifest"]
            ticket = c.need("ticket", proof["ticket"])
            if (proof["passed"] and proof["project"] == project["id"] and proof["verifier"] == c.instance
                    and c.need("proof", binding["candidate"])["run"] == proof["run"]
                    and proof["run"] == binding["verification"] and proof["candidate"] == binding["candidate"]
                    and manifest["policy"] == digest(policy) and manifest["intent"] == knowledge.pins(c, ticket)
                    and manifest["pins"] == binding["pins"] == delivery.heads(project)):
                route = execution.resolve(c, project, ticket)
                if proof["plan"].get("execution") != route or (route and not route["selected"]):
                    return result("blocked", "environment_executor_changed", "agent",
                                  "Recheck the current execution decision and verify the revision again.", **info)
                confirm(c, proof, info)
                return result("ready", "environment_verified", "none",
                              "Check the starting state again for each fresh run.", **info,
                              receipt=manifest["environment"]["receipt"], run=proof["run"], observed=proof["start"])
        except (Error, OSError, ValueError, TypeError, KeyError):
            return result("blocked", "environment_evidence_missing", "agent",
                          "Restore the verified evidence or recheck the exact revision.", **info)
    return result("unknown", "environment_unproven", "agent",
                  "Exercise the requested starting state with check.run and verify the integrated revision.", **info)
