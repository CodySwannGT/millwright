"""Bounded, advisory inspection of one in-memory Git snapshot. No path is opened."""

import hashlib
import posixpath
import re

MAX_FILES = 20000
MAX_BYTES = 8 << 20
MAX_FILE = 256 << 10
MAX_ROWS = 256
MAX_LINE = 768

# Keep reports independent of untrusted prompt bodies and command arguments.
MESSAGES = {
    "import.missing": "Relative guidance import absent from this snapshot. Check the path and inventory.",
    "import.outside": "Import resolves outside this repository. Confirm origin and authority separately.",
    "import.cycle": "Relative guidance imports form a cycle. Check loader handling.",
    "import.duplicate": "Same file imported twice. Check whether the loader deduplicates it.",
    "skill.duplicate": "Same skill name and definition. Check whether both registrations are active.",
    "skill.conflict": "Same skill name with different definitions. Compare scope and loader precedence.",
    "instruction.duplicate": "Repeated unconditional direction in overlapping scope. Compare effective loads.",
    "instruction.conflict": "Opposite directions for the same action. Check precedence and intended scope.",
    "ritual.delegation": "Unconditional delegation instruction. Compare optional coordination at equal authority.",
    "ritual.reviewer": "Recurring reviewer instruction. Verify which independent checks are required.",
    "ritual.budget": "Fixed action count. Distinguish a strategy preference from an authorized limit.",
    "harness.delegation": "Fixed delegation setting or loop. Verify reachability and compare optional dispatch.",
    "harness.reviewer": "Per-call or repeated reviewer invocation. Check independent roles and measured benefit.",
    "harness.budget": "Literal agent action limit. Trace its authority before testing alternative allocations.",
    "scan.limit": "Inspection bound reached. Review the remaining inventory separately.",
}

PATH = re.compile(r"[a-zA-Z0-9_./+ -]{1,300}")
GUIDES = {"agents.md", "agents.override.md", "claude.md", "gemini.md", "skill.md", "instructions.md",
          "copilot-instructions.md", ".cursorrules", ".windsurfrules", ".clinerules"}
LANG = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".sh")
HARNESS = re.compile(r"(?:^|[./_-])(?:agents?|harness|orchestrat(?:e|or|ion)|dispatch(?:er)?|"
                     r"prompts?|runners?|workers?|hooks?|codex|claude|workflows?|tool_calls?)(?:$|[./_-])")
IMPORT = re.compile(r"(?:@(?:import\s+)?|!include\s+)[`\"]?([./a-zA-Z0-9_+-]{1,300}\."
                    r"(?:md|mdc|txt|rules))[`\"]?", re.I)
PROTECTED = re.compile(r"\b(?:security|secrets?|credentials?|permissions?|approval|consent|safety|"
                       r"billing|dollars?|spend|cost|privacy|compliance|regulatory|independent|"
                       r"authori[sz]\w*|production|deployment|release|untrusted|quota|policy|payments?)\b|[$€£]")
DIRECTIVE = re.compile(r"(?:(always|never|must not|must|do not|you must not|you must) )?"
                       r"((?:use|delegate|invoke|run|call|load|spawn|launch|start|ask|request|assign|"
                       r"create|limit|stop|review|consult|perform|write|send|read) .+)")
RECURRING = re.compile(r"\b(?:before|after|for|on|at) (?:each|every|all) "
                       r"(?:single )?(?:tool |model |agent )?(?:calls?|steps?|actions?|turns?|requests?|tasks?)\b")
NUMBER = r"(?:[1-9][0-9]{0,3}|one|two|three|four|five|six|seven|eight|nine|ten)"
AGENTS = re.compile(r"^(?:delegate\b|(?:spawn|launch|start|use|assign|create) (?:at least |exactly )?"
                    r"(?:(?:a|an|the|" + NUMBER + r") )?(?:parallel )?(?:sub[- ]?)?agents?\b)")
COUNT = re.compile(r"\b" + NUMBER + r" (?:tool calls?|turns?|reasoning steps?|review rounds?|agent calls?)\b")
SETTING = re.compile(r"^(?:(?:export|const|let|var|readonly|self\.|this\.)\s*)?"
                     r"[\"']?([a-zA-Z_]{3,50})[\"']?\s*(?::\s*(?:bool|int|number|boolean)\s*)?[:=]\s*"
                     r"(true|[1-9][0-9]{0,3})\s*[,;]?\s*$", re.I)
FLAGS = {
    "delegation": {"forcedelegation", "requiredelegation", "alwaysdelegate", "forcesubagents",
                   "requiresubagents", "alwaysusesubagents"},
    "reviewer": {"revieweverycall", "revieweverytoolcall", "revieweachtoolcall", "reviewpercall",
                 "revieweveryturn", "alwaysreviewtoolcalls", "revieweachcall"},
    "budget": {"maxtoolcalls", "maxagentturns", "maxagentsteps", "maxreasoningsteps",
               "maxtoolcallsperturn", "toolcallbudget", "maxreviewrounds"},
}


def safe(path):
    return (isinstance(path, str) and PATH.fullmatch(path)
            and not any(p in ("", ".", "..") or p.startswith(".env") for p in path.split("/")))


def guide(path):
    name = posixpath.basename(path)
    return (name in GUIDES or name.endswith((".instructions.md", ".mdc", ".rules"))
            or (name.endswith(".md") and set(path.split("/")[:-1]).intersection(
                {"instructions", "agents", "prompts", "rules", "skills", ".claude", ".codex"})))


def harness(line, prior):
    match = SETTING.fullmatch(line)
    if match:
        name = match[1].replace("_", "").lower()
        for kind, names in FLAGS.items():
            if name in names and (match[2].lower() == "true") == (kind != "budget"):
                return "harness." + kind
    if re.match(r"^(?:await )?(?:run_?reviewer|review_?call|invoke_?reviewer)\(", line, re.I):
        if line == prior or re.match(r"^for (?:\w+ in (?:tool_)?calls:|\(const \w+ of toolCalls\))", prior):
            return "harness.reviewer"
    if re.match(r"^(?:await )?(?:spawn_?agent|delegate)\(", line, re.I) and re.fullmatch(
            r"for \w+ in range\([2-9]\):", prior):
        return "harness.delegation"
    return None


def scan(files):
    """Return advisory evidence only. Never infer that a rule may be relaxed."""
    findings = []

    def emit(code, path, line=1, source=None):
        if len(findings) >= MAX_ROWS:
            return
        row = dict(code=code, path=path, line=line, detail=MESSAGES[code])
        if source:
            row["source"] = source
        findings.append(row)

    if len(files) > MAX_FILES:
        emit("scan.limit", ".")
        return findings
    paths = sorted(path for path in files if safe(path))
    imports, skills, rules = {}, {}, {}
    budget = MAX_BYTES
    queue = [p for p in paths if guide(p.lower())]
    # Follow local directives only inside the supplied map, never the filesystem.
    pending = set(queue)
    queue.extend(p for p in paths if p.lower().endswith(LANG) and HARNESS.search(p.lower()))
    for path in queue:
        if len(findings) >= MAX_ROWS:
            break
        text = files[path]
        if not isinstance(text, str) or len(text) > MAX_FILE:
            emit("scan.limit", path)
            continue
        data = text.encode("utf8", "replace")
        budget -= len(data)
        if budget < 0:
            emit("scan.limit", path)
            break
        if len(data) > MAX_FILE:
            emit("scan.limit", path)
            continue
        lines = text.splitlines()
        skill = posixpath.basename(path).lower() == "skill.md"
        scope = posixpath.dirname(path)
        if posixpath.basename(scope) in (".claude", ".codex", ".github"):
            scope = posixpath.dirname(scope)
        if skill and lines and lines[0].strip() == "---":
            for i, item in enumerate(lines[1:60], 2):
                if item.strip() == "---":
                    break
                name = re.fullmatch(r"""name:\s*['"]?([\w.-]{1,90})['"]?\s*""", item)
                if name:
                    key = name[1].lower()
                    fingerprint = hashlib.sha256(text.strip().replace("\r\n", "\n").encode("utf8", "replace")).digest()
                    if key in skills:
                        source, earlier = skills[key]
                        # One canonical skill is rendered into two host-specific discovery paths.
                        native = {"skills/millwright/SKILL.md", ".agents/skills/millwright/SKILL.md",
                                  ".claude/skills/millwright/SKILL.md"}
                        if fingerprint != earlier or not {path, source} <= native:
                            emit("skill.duplicate" if fingerprint == earlier else "skill.conflict", path, i, source)
                    else:
                        skills[key] = path, fingerprint
                    break
        prior, fence, comment = "", "", False
        seen = set()
        for number, raw in enumerate(lines, 1):
            if len(findings) >= MAX_ROWS:
                break
            if len(raw) > MAX_LINE:
                prior = ""
                continue
            line = raw.strip()
            if path not in pending:
                code = harness(line, prior)
                if code:
                    emit(code, path, number)
                prior = line
                continue
            if line.startswith(("```", "~~~")):
                if not fence or fence == line[:3]:
                    fence = "" if fence else line[:3]
                continue
            if fence:
                continue
            if comment or "<!--" in line:
                comment = "-->" not in line
                continue
            if not line or line[0] in ">#" or raw.startswith(("    ", "\t")):
                continue
            ref = IMPORT.fullmatch(line)
            if ref:
                target = posixpath.normpath(posixpath.join(posixpath.dirname(path), ref[1]))
                if not safe(target):
                    emit("import.outside", path, number)
                elif target not in files:
                    emit("import.missing", path, number)
                elif target in seen:
                    emit("import.duplicate", path, number, target)
                else:
                    seen.add(target)
                    imports.setdefault(path, []).append((target, number))
                    if target not in pending:
                        queue.append(target)
                        pending.add(target)
                continue
            clean = re.sub(r"^(?:[-*+] |\d+\. )", "", line).replace("**", "").replace("`", "")
            clean = " ".join(clean.lower().rstrip(".!").split())
            if PROTECTED.search(clean) or re.search(r"\b(?:unless|when|if|except|may|might|optional|consider)\b", clean):
                continue
            recurring = RECURRING.search(clean)
            directive = DIRECTIVE.fullmatch(RECURRING.sub("", clean).strip(" ,:"))
            if not directive:
                continue
            modifier, action = directive.groups()
            negative = modifier in ("never", "must not", "do not", "you must not")
            if not recurring and (modifier or len(action.split()) >= 4):
                key = (scope, action)
                previous = rules.get(key)
                if previous:
                    emit("instruction.duplicate" if previous[1] == negative else "instruction.conflict",
                         path, number, previous[0])
                else:
                    rules[key] = path, negative
            if not negative and AGENTS.search(action) and (modifier or recurring or "exactly " in action):
                emit("ritual.delegation", path, number)
            if recurring and not negative and re.search(r"\breview(?:er|ers)?\b", action):
                emit("ritual.reviewer", path, number)
            if COUNT.search(action) and re.search(r"\b(?:exactly|at most|no more than|limit|stop after)\b", action):
                emit("ritual.budget", path, number)

    # Iterative DFS bounds work by distinct files and edges even on deep cycles.
    active, done = set(), set()
    for origin in imports:
        if origin in done:
            continue
        stack = [(origin, iter(imports[origin]))]
        active.add(origin)
        while stack:
            node, edges = stack[-1]
            edge = next(edges, None)
            if edge is None:
                stack.pop()
                active.remove(node)
                done.add(node)
            elif edge[0] in active:
                emit("import.cycle", node, edge[1], edge[0])
            elif edge[0] not in done:
                active.add(edge[0])
                stack.append((edge[0], iter(imports.get(edge[0], []))))
    if len(findings) == MAX_ROWS:
        final = findings.pop()
        emit("scan.limit", final["path"], final["line"])
    return findings
