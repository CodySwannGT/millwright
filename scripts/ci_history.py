"""Summarize how a project's own checks really ran, with the operator's existing gh access. Preview by default."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys

here = Path(__file__).resolve().parent
sys.path[:0] = [str(here), str(here.parent / "engine")]
from ci_baseline import Parser
from ci_outcomes import rpc
import check_history
from core import Error
from factory_common import ID, Invalid, require, valid


def gh(args, data=None):
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", GH_DEBUG="")
    try:
        done = subprocess.run(["gh", "api", "--hostname", "github.com", *args], capture_output=True, timeout=40, env=env,
                              **(dict(input=data) if data else dict(stdin=subprocess.DEVNULL)))
        reply = json.loads(done.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Error("unavailable") from None
    if done.returncode and "data" not in reply and "errors" not in reply:
        denied = isinstance(reply, dict) and str(reply.get("status")) in ("401", "403", "404")
        raise Error("no_access" if denied else "unavailable")
    return reply


def access(source):
    def ask(query, variables):
        return check_history.answer(gh(["graphql", "--input", "-"],
                                       json.dumps(dict(query=query, variables=variables)).encode()))

    return ask, lambda path: gh(["--method", "GET", f"/repos/{source['repo']}{path}"])


def main():
    p = Parser(prog="millwright ci history", description=__doc__, allow_abbrev=False)
    p.add_argument("--project", required=True)
    p.add_argument("--record", action="store_true", help="keep the summary for the project's readiness report")
    try:
        args = p.parse_args()
        require(valid(ID, args.project), "invalid_project")
        found = rpc("record", kind="project", id=args.project)
        project = found["result"]
        known = check_history.sources(project)
        with ThreadPoolExecutor(4) as pool:
            result = check_history.gather(project, lambda name: access(known[name]), pool.map)
        if args.record:
            rpc("guardrail.history", target=found["instance"], project=args.project, repositories=result)
        print(json.dumps(dict(schema=1, ok=True, result=dict(project=args.project, recorded=args.record,
                                                            repositories=result)), ensure_ascii=False, indent=2))
        return 0
    except (Invalid, Error) as exc:
        reason = str(exc)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        reason = "check_history_unavailable"
    print(json.dumps(dict(schema=1, ok=False, reason=reason)))
    return 2


if __name__ == "__main__":
    sys.exit(main())
