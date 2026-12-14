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


class Quality:
    tools = {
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
        "quality_intake": tool(
            "quality_intake", "Read the selected project's pinned inventory summary and gaps.", {}, True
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

    def __init__(self, project):
        self.project = project
        self.exe = ROOT / (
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
                raise ToolError("check_project_and_rule")
            return data["result"]
        except (OSError, KeyError, ValueError, subprocess.TimeoutExpired) as exc:
            raise ToolError("controller_unavailable") from exc

    def invoke(self, name, arguments):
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
