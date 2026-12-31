#!/usr/bin/env python3
"""Read-only stdio tools for a single operator-selected Millwright project."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/product"))
from mcp_stdio import Server, ToolError, result, serve, tool


ROOT = Path(__file__).resolve().parents[1]
# Mirror controller identifiers at the tool boundary, including the double-dot exclusion.
ID_PATTERN = r"^(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$"
ID_SCHEMA = {"type": "string", "minLength": 1, "maxLength": 100, "pattern": ID_PATTERN}


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(ID_PATTERN, value) is not None


def mission_tool():
    spec = tool(
        "mission_status",
        "Read current mission checks and separate human and agent gaps in the selected project. "
        "Optionally filter by mission id. This does not scan or create work.",
        {"project": ID_SCHEMA, "id": ID_SCHEMA},
        True,
    )
    spec["inputSchema"]["required"] = ["project"]
    return spec


def mission_view(report, project, selected=None):
    """Expose controller-generated status fields. Omit free text and underlying evidence."""
    def require(condition):
        if not condition:
            raise ToolError("invalid_mission_response")

    def summary(row, fields):
        require(isinstance(row, dict) and row.get("project", project) == project)
        require(all(isinstance(row.get(key), str) for key in fields))
        return {key: row[key] for key in fields}

    def gap(row, grouped=False):
        item = summary(row, ("kind", "state", "reason", "next"))
        for key in ("id", "action", "ticket", "owner", "question", "environment", "expect", "via", "scope", "outcome"):
            if row.get(key) is not None:
                require(isinstance(row[key], str))
                item[key] = row[key]
        if grouped:
            refs = row.get("missions")
            require(isinstance(refs, list) and refs and all(valid_id(ref) and ref in ids for ref in refs))
            item["missions"] = refs
        return item

    result = summary(report, ("project", "state"))
    require(all(isinstance(report.get(k), list) for k in ("missions", "human", "agent")))
    require(report["missions"])
    ids = set()
    result["missions"] = []
    for row in report["missions"]:
        entry = summary(row, ("id", "state"))
        key = entry["id"]
        require(valid_id(key) and key not in ids and selected in (None, key))
        require(type(row.get("rev")) is int and isinstance(row.get("checks"), list))
        ids.add(key)
        entry.update(rev=row["rev"], checks=[gap(check) for check in row["checks"]])
        result["missions"].append(entry)
    for actor in ("human", "agent"):
        result[actor] = [gap(row, grouped=True) for row in report[actor]]
    return result


def observation_tools():
    count = {"type": "integer", "minimum": 0}
    window = dict(
        metric=ID_SCHEMA,
        since=count,
        until=count,
        filters={"type": "object", "additionalProperties": ID_SCHEMA},
        group_by=ID_SCHEMA,
        limit=dict(count, minimum=1, maximum=10),
        offset=count,
        version=ID_SCHEMA,
    )
    specs = {}
    for name, description, fields, required in [
        (
            "metrics_timeline",
            "Read observed CI overlap on one run. IDs are strings.",
            dict(
                repository=ID_SCHEMA,
                run_id=ID_SCHEMA,
                attempt=ID_SCHEMA,
                limit=dict(count, minimum=1, maximum=10),
                offset=count,
            ),
            ["repository", "run_id", "attempt"],
        ),
        (
            "metrics_score",
            "Read per-start verified outcomes after a declared observation window.",
            dict(
                window=count,
                since=count,
                until=count,
                risk=ID_SCHEMA,
                role=ID_SCHEMA,
                cohort=ID_SCHEMA,
                basis=ID_SCHEMA,
            ),
            ["window"],
        ),
        (
            "metrics_reconcile",
            "Check whether allocations account for an entire provider billing period.",
            dict(provider=ID_SCHEMA, period=ID_SCHEMA),
            ["provider", "period"],
        ),
        ("ticket_refinement", "Inspect investigation, implementation readiness and case evidence. Optionally compare with a baseline or earlier run.",
         dict(ticket=ID_SCHEMA, baseline=ID_SCHEMA), ["ticket"]),
        ("metrics_catalog", "List project measures and units.", {}, []),
        (
            "metrics_query",
            "Read local aggregate evidence and coverage, UTC seconds.",
            dict(window, samples={"type": "boolean"}),
            ["metric"],
        ),
        (
            "metrics_compare",
            "Compare windows either side of split, with no causal claim.",
            dict(window, split=count),
            ["metric", "since", "split", "until"],
        ),
        ("metrics_explain", "Trace a local receipt to related observations.", dict(ref=ID_SCHEMA), ["ref"]),
        (
            "improvement_next",
            "Inspect outcomes, costs, trial state and available next steps.",
            dict(since=count),
            [],
        ),
    ]:
        spec = tool(name, description, fields, True)
        spec["inputSchema"]["required"] = required
        specs[name] = spec
    return specs


OBSERVATIONS = observation_tools()


class Quality:
    tools = {
        **OBSERVATIONS,
        "mission_status": mission_tool(),
        "github_inventory": tool(
            "github_inventory",
            "Read the selected project's GitHub App actions, permission limits and last identity probe offline.",
            {}, True
        ),
        "intent_inspect": tool(
            "intent_inspect",
            "Read observations, unresolved fields, affected tickets, pending question and effective decision "
            "for a rule in the operator-selected project.",
            {"project": ID_SCHEMA, "rule": ID_SCHEMA},
            True,
        ),
        "guidance_selection": tool(
            "guidance_selection", "Inspect proposed and included lesson IDs for one attempt. Start at offset 0.",
            {"attempt": ID_SCHEMA, "offset": {"type": "integer", "minimum": 0}}, True
        ),
        "guidance_audit": tool(
            "guidance_audit", "Review instruction drift, harness patterns and aggregate usage for this project.", {}, True
        ),
        "lanes_readiness": tool(
            "lanes_readiness",
            "Read branch policy drift and counts of outstanding ports for the selected project.",
            {}, True,
        ),
        "quality_guardrails": tool(
            "quality_guardrails",
            "Read which needs the selected project has covered, how that is known and what to do next. No policy changes.",
            {}, True,
        ),
        "quality_intake": tool(
            "quality_intake", "Read the selected project's pinned inventory summary and gaps.", {}, True
        ),
        "project_knowledge": tool(
            "project_knowledge",
            "Ask what was decided, seen and answered in this project, what it wants and what its words mean. Ask again in other "
            "words if nothing fits. The answer names its sources and permits nothing. It holds no text from the project's "
            "documents or code. Search those yourself if you may read them.",
            {"query": {"type": "string", "minLength": 1, "maxLength": 512},
             "limit": {"type": "integer", "minimum": 1, "maximum": 20}}, True
        ),
        "quality_catalog": tool(
            "quality_catalog", "Discover built-in rule IDs, severity and meaning.", {}, True
        ),
        "evaluate_rule": tool(
            "evaluate_rule",
            "Read measured detection, review and cost evidence without changing enforcement.",
            {"rule": {"type": "string", "minLength": 1, "maxLength": 160}},
            True,
        ),
    }

    tools["project_knowledge"]["inputSchema"]["required"] = ["query"]

    def __init__(self, project):
        self.project = project
        self.exe = os.getenv("MW_BIN") or ROOT / (
            "bin/millwright" if (ROOT / "bin/millwright").exists() else "target/release/millwright"
        )

    def rpc(self, op, **args):
        try:
            reply = subprocess.run(
                [self.exe, "rpc"],
                input=json.dumps(dict(schema=1, op=op, args=args)),
                text=True,
                capture_output=True,
                timeout=60,
            )
            data = json.loads(reply.stdout)
            if reply.returncode != 0 or not data["ok"]:
                if op == "mission.status":
                    if data.get("reason") == "missing_mission":
                        raise ToolError("missing_mission")
                    raise ToolError("check_project_and_mission")
                raise ToolError("check_project_and_rule")
            return data["result"]
        except (OSError, KeyError, ValueError, subprocess.TimeoutExpired) as exc:
            raise ToolError("controller_unavailable") from exc

    def invoke(self, name, arguments):
        if name in OBSERVATIONS:
            schema = OBSERVATIONS[name]["inputSchema"]
            if (not set(schema["required"]) <= arguments.keys() <= schema["properties"].keys()
                    or type(arguments.get("limit", 1)) is not int or arguments.get("limit", 1) > 10):
                raise ToolError("invalid_observation_scope")
            if name=="metrics_timeline":
                arguments={"limit":10,**arguments}
            op = "ticket.refine" if name == "ticket_refinement" else name.replace("_", ".", 1)
            view = self.rpc(op, project=self.project, **arguments)
            if view.get("project") != self.project:
                raise ToolError("invalid_observation_scope")
            if "progress" in view:
                # Installation size and cursor belong to the operator.
                view.pop("progress")
            if name=="metrics_catalog":
                view["scopes"]=["local"]
            for key in ("before","after"):
                if isinstance(view.get(key), dict):
                    view[key].pop("progress", None)
            return result(view)
        if name == "github_inventory":
            if arguments:
                raise ToolError("invalid_scope")
            return result(self.rpc("github.inventory", project=self.project))
        if name == "mission_status":
            if set(arguments) not in ({"project"}, {"project", "id"}) or not all(map(valid_id, arguments.values())):
                raise ToolError("invalid_mission_scope")
            if arguments["project"] != self.project:
                raise ToolError("project_out_of_scope")
            report = self.rpc("mission.status", **arguments)
            return result(mission_view(report, self.project, arguments.get("id")))
        if name == "intent_inspect":
            if set(arguments) != {"project", "rule"} or not all(map(valid_id, arguments.values())):
                raise ToolError("invalid_intent_scope")
            if arguments["project"] != self.project:
                raise ToolError("project_out_of_scope")
            rule = arguments["rule"]
            view = self.rpc("intent.inspect", project=self.project, rule=rule)
            if (not isinstance(view, dict) or view.get("project") != self.project
                    or view.get("rule") != rule or type(view.get("configured")) is not bool):
                raise ToolError("invalid_intent_response")
            fields = ("project", "rule", "configured")
            if view["configured"]:
                fields += ("observations", "missing", "tickets", "question", "decision")
            if not all(key in view for key in fields):
                raise ToolError("invalid_intent_response")
            if view["configured"]:
                for key in ("question", "decision"):
                    item = view[key]
                    if item is not None and (not isinstance(item, dict) or item.get("project") != self.project
                                             or item.get("rule" if key == "question" else "id") != rule):
                        raise ToolError("invalid_intent_response")
                fields += ("scope", "scheduled", "options", "conflicting", "known", "base", "discovery")
            return result({key: view[key] for key in fields if key in view})
        if name == "guidance_selection":
            if (set(arguments) != {"attempt", "offset"} or not valid_id(arguments["attempt"])
                    or type(arguments["offset"]) is not int or arguments["offset"] < 0):
                raise ToolError("invalid_selection")
            return result(self.rpc("guidance.selection", project=self.project, **arguments))
        if name == "project_knowledge":
            query = arguments.get("query")
            if (not {"query"} <= set(arguments) <= {"query", "limit"} or not isinstance(query, str) or not 1 <= len(query) <= 512
                    or type(arguments.get("limit", 1)) is not int or not 1 <= arguments.get("limit", 1) <= 20):
                raise ToolError("invalid_question")
            view = self.rpc("ontology.ask", project=self.project, **arguments)
            if not isinstance(view, dict) or view.get("project") != self.project or view.get("authorized") is not False:
                raise ToolError("invalid_knowledge_response")
            # Whoever may read decisions may not for that reason read the source. So only these leave the factory here.
            return result({key: view[key] for key in ("project", "facts", "authority", "authorized")})
        if name == "evaluate_rule":
            rule = arguments.get("rule")
            if set(arguments) != {"rule"} or not isinstance(rule, str) or not 1 <= len(rule) <= 160:
                raise ToolError("invalid_rule")
            review = self.rpc("quality.evaluate", project=self.project, rule=rule)
            return result({k: review[k] for k in ("verdict", "reason", "metrics")})
        if arguments:
            raise ToolError("unexpected_arguments")
        if name == "guidance_audit":
            return result(self.rpc("guidance.audit", project=self.project))
        if name == "lanes_readiness":
            report = self.rpc("lanes.readiness", project=self.project)
            keys = {"project", "mode", "drift", "incoming", "awaiting_ports", "ticket_grant_required", "authorized"}
            if (not isinstance(report, dict) or set(report) != keys or report["project"] != self.project
                    or report["mode"] not in ("default", "assessed", "configured")
                    or report["authorized"] is not False
                    or report["ticket_grant_required"] is not (report["mode"] == "configured")
                    or any(type(report[x]) is not int or report[x] < 0 for x in ("incoming", "awaiting_ports"))
                    or not isinstance(report["drift"], list)
                    or any(v not in ("lane_policy_changed", "branch_rules_changed", "lane_sources_changed",
                                     "lane_review_required") for v in report["drift"])):
                raise ToolError("invalid_lane_response")
            return result(report)
        if name == "quality_guardrails":
            report = self.rpc("quality.guardrails", project=self.project)
            if not isinstance(report, dict) or report.get("project") != self.project or report.get("advisory") is not True:
                raise ToolError("invalid_guardrail_response")
            return result(report)
        if name == "quality_intake":
            intake = self.rpc("record", kind="quality_intake", id=self.project)
            return result({k: intake[k] for k in ("project", "summary", "pins", "controls", "gaps")})
        if name == "quality_catalog":
            return result(self.rpc("quality.packs"))
        raise ToolError("unknown_tool")


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project", required=True)
    project = parser.parse_args().project
    if not valid_id(project):
        parser.error("invalid project ID")
    agent = Quality(project)
    version = json.loads((ROOT / "docs/changelog.json").read_text())["history"][0]["version"]
    serve(Server(agent, "millwright-quality", version))
