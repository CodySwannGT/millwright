"""Opt-in language checks. Only the installed analyzers run, never the submitted files."""

import ast
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import tokenize
from pathlib import Path

if __name__ != "__main__":
    from core import Error, require

PACKS = {
    "python": "Python syntax, SQL parameters, process invocation, defaults, exception handling and suppressions",
    "react": "TypeScript and React syntax, UI boundaries, component lifetime, accessible controls and tokens",
    "ruby": "Ruby syntax, indirect dispatch, query construction, parameter scope, callbacks and suppressions",
}
SUFFIXES = {
    "python": (".py", ".pyi", ".pyw"),
    "react": (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"),
    "ruby": (".rb", ".rake", ".gemspec", ".ru"),
}
ROOT = Path(__file__).resolve().parent

# Evidence and messages live here so every adapter has the same finding interface.
RULES = {
    "py.syntax": ("error", "Python cannot parse or compile this source."),
    "py.mutable-default": ("error", "Allocate mutable defaults per call or use an explicit shared object."),
    "py.dynamic-shell": ("error", "Pass an argv sequence without a shell for variable input."),
    "py.sql-value": ("error", "Bind query values through the database API instead of formatting the query."),
    "py.silent-exception": ("warning", "Handle a specific expected exception or report the failure."),
    "py.suppression": ("warning", "Explain the local suppression in the comment."),
    "ui.syntax": ("error", "The TypeScript or JSX parser rejected this source."),
    "ui.view-hook": ("warning", "Keep a presentation view independent of hooks. Pass the result as a prop."),
    "ui.nested-component": (
        "warning",
        "Move the component out of the render function to preserve its identity.",
    ),
    "ui.icon-label": ("error", "Provide an accessible name for the icon-only action."),
    "ui.raw-color": ("warning", "Use a design token for this hardcoded presentation color."),
    "ui.native-boundary": ("warning", "Import platform controls through the shared UI layer."),
    "ui.fixture-import": ("error", "Keep test fixture dependencies outside runtime code."),
    "ui.suppression": ("warning", "Explain why the lint or type-check exception is needed."),
    "rb.syntax": ("error", "The Ruby parser rejected this source."),
    "rb.dynamic-send": (
        "warning",
        "Review dynamic method dispatch. Prefer an explicit set of allowed methods.",
    ),
    "rb.sql-value": ("error", "Use bound parameters or structured predicates instead of interpolating SQL."),
    "rb.unfiltered-params": ("error", "Select permitted request fields before assigning attributes."),
    "rb.unscoped-skip": ("warning", "Limit the skipped callback to intended actions or a condition."),
    "rb.direct-write": ("warning", "Check whether this write can safely bypass validations and callbacks."),
    "rb.suppression": ("warning", "Explain why the local lint exception is needed."),
}


def _dynamic_text(node):
    if isinstance(node, ast.JoinedStr):
        return any(isinstance(item, ast.FormattedValue) for item in node.values)
    if isinstance(node, ast.BinOp):
        return isinstance(node.op, ast.Mod) or not (
            isinstance(node.left, ast.Constant) and isinstance(node.right, ast.Constant)
        )
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return node.func.attr in ("format", "format_map")
    return False


def _formatted_values(node):
    """Only match value slots. A placeholder for an identifier needs a separate policy."""
    if isinstance(node, ast.JoinedStr):
        for i, child in enumerate(node.values):
            if isinstance(child, ast.FormattedValue) and i and isinstance(node.values[i - 1], ast.Constant):
                yield node.values[i - 1].value
    elif isinstance(node, ast.BinOp) and isinstance(node.left, ast.Constant):
        if isinstance(node.left.value, str) and _dynamic_text(node):
            yield node.left.value.split("%", 1)[0]
    elif isinstance(node, ast.Call) and _dynamic_text(node) and isinstance(node.func.value, ast.Constant):
        if isinstance(node.func.value.value, str):
            yield node.func.value.value.split("{", 1)[0]


def _python(source, path):
    try:
        tree = ast.parse(source)
        compile(tree, "<input>", "exec", dont_inherit=True)
    except (SyntaxError, ValueError) as exc:
        return [("py.syntax", getattr(exc, "lineno", None) or 1)]
    found = []
    modules = {"subprocess"}
    functions = set()
    for item in ast.walk(tree):
        if isinstance(item, ast.Import):
            modules.update(a.asname or a.name for a in item.names if a.name == "subprocess")
        elif isinstance(item, ast.ImportFrom) and item.module == "subprocess":
            functions.update(a.asname or a.name for a in item.names)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            for arg in [*node.args.defaults, *node.args.kw_defaults]:
                if isinstance(arg, (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)):
                    found.append(("py.mutable-default", arg.lineno))
        elif (
            isinstance(node, ast.ExceptHandler) and len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
        ):
            if node.type is None or getattr(node.type, "id", "") in ("Exception", "BaseException"):
                found.append(("py.silent-exception", node.lineno))
        elif isinstance(node, ast.Call):
            fn = node.func
            if (
                isinstance(fn, ast.Attribute)
                and fn.attr in ("execute", "executemany", "executescript")
                and node.args
            ):
                if any(
                    re.search(
                        r"(?:[\w\]\")]\s*(?:=|!=|<>|<=?|>=?)|\b(?:like|limit|offset)|\b(?:values|in)\s*\()\s*['\"]?\s*$",
                        prefix,
                        re.I,
                    )
                    for prefix in _formatted_values(node.args[0])
                ):
                    found.append(("py.sql-value", node.lineno))
            subprocess_call = (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id in modules
                and fn.attr in ("run", "Popen", "call", "check_call", "check_output")
            ) or (isinstance(fn, ast.Name) and fn.id in functions)
            if subprocess_call and any(
                k.arg == "shell" and isinstance(k.value, ast.Constant) and k.value.value is True
                for k in node.keywords
            ):
                command = (
                    node.args[0]
                    if node.args
                    else next((k.value for k in node.keywords if k.arg == "args"), None)
                )
                if command is not None and not isinstance(command, ast.Constant):
                    found.append(("py.dynamic-shell", node.lineno))
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type != tokenize.COMMENT:
            continue
        text = token.string
        rule = r"^#\s*(?:noqa\b|nosec\b|(?:type|pyright):\s*ignore\b|pylint:\s*disable\b)"
        if re.match(rule, text, re.I) and not re.search(r"\s(?:--|#)\s*\S", text):
            found.append(("py.suppression", token.start[0]))
    return found


def _python_main():
    import warnings

    warnings.simplefilter("ignore", SyntaxWarning)
    rows = []
    for i, (path, text) in enumerate(json.load(sys.stdin)):
        rows.extend([i, rule, line] for rule, line in _python(text, path))
    print(json.dumps(dict(tool="CPython " + sys.version.split()[0], findings=rows)))


def _matches(pack, path):
    return path.lower().endswith(SUFFIXES[pack]) or (
        pack == "ruby" and path.rsplit("/", 1)[-1] in ("Gemfile", "Rakefile", "Guardfile")
    )


def _command(pack):
    if pack == "python":
        return [sys.executable, "-I", "-S", "-B", str(ROOT / "quality_packs.py")]
    tool = "node" if pack == "react" else "ruby"
    binary = shutil.which(tool)
    if not binary:
        raise Error("pack_unavailable", f"{pack} needs {tool} on the trusted tool path")
    if pack == "ruby":
        return [binary, "--disable=gems,rubyopt", str(ROOT / "quality_ruby.rb")]
    bundle = ROOT.parent / "node_modules/playwright/lib/transform/babelBundle.js"
    if not bundle.is_file():
        raise Error("pack_unavailable", "Install the locked Playwright dependency in the controller")
    return [binary, "--max-old-space-size=384", str(ROOT / "quality_react.js"), str(bundle)]


def _analyze(pack, files):
    require(pack in PACKS, "unsupported_pack", str(pack))
    command = _command(pack)
    inputs = []
    count = 0
    for path in sorted(files):
        if not _matches(pack, path):
            continue
        content = files[path]
        count += len(content)
        require(
            count <= 64 << 20 and len(content) <= 4 << 20 and len(inputs) < 12000, "pack_input_limit", pack
        )
        try:
            source = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise Error("pack_encoding", f"{pack} requires UTF-8 sources") from None
        inputs.append([path, source])
    try:
        # No project paths on import search paths. No app config, credentials, eval or plug-ins.
        with tempfile.TemporaryDirectory() as scratch:
            result = subprocess.run(
                command,
                input=json.dumps(inputs, ensure_ascii=False).encode(),
                capture_output=True,
                cwd=scratch,
                env={"HOME": scratch, "LANG": "C.UTF-8"},
                timeout=45,
            )
        require(result.returncode == 0, "pack_unavailable", f"{pack} parser exited {result.returncode}")
        report = json.loads(result.stdout)
        require(isinstance(report["tool"], str) and isinstance(report["findings"], list), "pack_protocol")
        findings = []
        for index, rule, line in report["findings"]:
            require(
                type(index) is int and 0 <= index < len(inputs) and type(line) is int and line > 0,
                "pack_protocol",
                pack,
            )
            severity, message = RULES[rule]
            findings.append(
                dict(rule=rule, path=inputs[index][0], line=line, severity=severity, message=message)
            )
        findings.sort(key=lambda f: (f["path"], f["line"], f["rule"]))
        return report["tool"], findings
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Error("pack_unavailable", f"{pack}: {type(exc).__name__}") from None
    except (KeyError, TypeError, ValueError) as exc:
        raise Error("pack_protocol", f"{pack}: {type(exc).__name__}") from None


def run(pack: str, files: dict[str, bytes]) -> list[dict]:
    """Run against immutable relative path/byte inputs. Analyzer faults never become an empty list."""
    return _analyze(pack, files)[1]


# Every shipped rule must distinguish an original independently runnable contrast.
PAIRS = {
    "py.syntax": ("main.py", "def build(): return 1", "def build(: return 1"),
    "py.mutable-default": (
        "main.py",
        "def write(out=None): return out",
        "def write(out=[]): return out",
    ),
    "py.dynamic-shell": (
        "main.py",
        "import subprocess\nsubprocess.run(['echo', value])",
        'import subprocess\nsubprocess.run(f"echo {value}", shell=True)',
    ),
    "py.sql-value": (
        "main.py",
        'db.execute("select 1 where item = ?", (item,))',
        'db.execute(f"select 1 where item = {item}")',
    ),
    "py.silent-exception": (
        "main.py",
        "try: load()\nexcept FileNotFoundError: pass",
        "try: load()\nexcept Exception: pass",
    ),
    "py.suppression": (
        "main.py",
        "import api  # noqa: F401 -- public export",
        "import api  # noqa: F401",
    ),
    "ui.syntax": ("Cell.tsx", "const value: number = 7", "const value: number = ;"),
    "ui.view-hook": (
        "Cell.view.tsx",
        "function Cell({n}:Props){return <b>{n}</b>}",
        "function Cell(){const [n]=React.useState(1);return <b>{n}</b>}",
    ),
    "ui.nested-component": (
        "Cell.tsx",
        "const Name=()=> <b/>; function Cell(){return <Name/>}",
        "function Cell(){const Name=()=> <b/>;return <Name/>}",
    ),
    "ui.icon-label": (
        "Cell.tsx",
        'const Edit=()=> <button aria-label="Edit"><Icon/></button>',
        "const Edit=()=> <button><Icon/></button>",
    ),
    "ui.raw-color": (
        "Cell.tsx",
        "const text=<span style={{color:theme.ink}}/>",
        "const text=<span style={{color:'#151515'}}/>",
    ),
    "ui.native-boundary": (
        "Cell.tsx",
        "import {Text} from './ui'",
        "import {Text} from 'react-native'",
    ),
    "ui.fixture-import": (
        "Cell.ts",
        "import {items} from './data/items'",
        "import {items} from './fixtures/items'",
    ),
    "ui.suppression": (
        "Cell.ts",
        "// @ts-expect-error: legacy package lacks types\ncall()",
        "// @ts-expect-error\ncall()",
    ),
    "rb.syntax": ("entry.rb", "class Entry; end", "class Entry)"),
    "rb.dynamic-send": ("entry.rb", "obj.send(:state)", "obj.send(field)"),
    "rb.sql-value": (
        "entry.rb",
        'Item.where("id = ?", id)',
        'Item.where("id = #{id}")',
    ),
    "rb.unfiltered-params": (
        "entry.rb",
        "params.require(:item).permit(:title)",
        "params.require(:item).permit!",
    ),
    "rb.unscoped-skip": (
        "entry.rb",
        "skip_before_action :identify, only: :index",
        "skip_before_action :identify",
    ),
    "rb.direct-write": ("entry.rb", "item.update(state: 1)", "item.update_columns(state: 1)"),
    "rb.suppression": (
        "entry.rb",
        "# rubocop:disable Metrics/AbcSize -- generated lookup\nlookup()",
        "# rubocop:disable Metrics/AbcSize\nlookup()",
    ),
}


def prove(pack: str) -> dict:
    """Analyze clean and defective inputs together, checking the exact rule and severity."""
    prefix = {"python": "py.", "react": "ui.", "ruby": "rb."}.get(pack)
    require(prefix, "unsupported_pack", str(pack))
    rules = {rule for rule in RULES if rule.startswith(prefix)}
    require(rules and rules == {rule for rule in PAIRS if rule.startswith(prefix)}, "pack_coverage", pack)
    files = {}
    paths = {}
    for rule in sorted(rules):
        path, good, bad = PAIRS[rule]
        a, b = f"src/{rule}/positive/{path}", f"src/{rule}/negative/{path}"
        files[a], files[b] = good.encode(), bad.encode()
        paths[rule] = a, b
    tool, findings = _analyze(pack, files)
    cases = []
    for rule, (a, b) in paths.items():
        benign = [f for f in findings if f["path"] == a]
        defective = [f for f in findings if f["path"] == b]
        require(not benign and [f["rule"] for f in defective] == [rule], "pack_control_failed", rule)
        cases.append(
            dict(
                rule=rule,
                good=hashlib.sha256(files[a]).hexdigest(),
                bad=hashlib.sha256(files[b]).hexdigest(),
                detected=True,
                clean=True,
                observed=defective,
            )
        )
    return dict(pack=pack, passed=True, tool=tool, cases=cases)


if __name__ == "__main__":
    _python_main()
