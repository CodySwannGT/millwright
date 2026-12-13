#!/usr/bin/env python3
"""Read-only stdio tools for a single operator-selected Millwright project."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/product"))
from mcp_stdio import Server, ToolError, result, serve, tool


ROOT = Path(__file__).resolve().parents[1]


class Quality:
    tools = {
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
    agent = Quality(parser.parse_args().project)
    version = json.loads((ROOT / "docs/changelog.json").read_text())["history"][0]["version"]
    serve(Server(agent, "millwright-quality", version))
