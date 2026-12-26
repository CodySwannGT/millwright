"""Controller-owned inline driver. Runs only inside the isolated Python container."""
import ast
import builtins
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def run(trial=None):
    marker, _, program, isolated = sys.argv[1:5]
    sys.argv = ["-c", *sys.argv[5:]]
    if not int(isolated):
        sys.path.insert(0, os.getcwd())
    passed, reported, printed = [], [], set()
    # Only unbound, direct calls in the registered program are observations.
    # Python still resolves local, imported and shadowed helpers normally.
    unbound = object()
    select_key, read_key = ("_mw_" + os.urandom(12).hex() for _ in range(2))
    observed = False
    def registered():
        caller = sys._getframe(2)
        return caller.f_globals is namespace and caller.f_code.co_filename == "<registered-check>"
    def record(name, result):
        nonlocal observed
        if not registered() or not observed:
            raise ValueError("report_case requires an observed condition")
        observed = False
        reported.append((name, result))
    def select(function):
        nonlocal observed
        if function is not unbound:
            return function
        observed = False
        return record
    def read(name, value):
        nonlocal observed
        if registered() and value is not vars(builtins).get(name, unbound):
            observed = True
        return value
    class Condition(ast.NodeTransformer):
        def visit_Name(self, node):
            if isinstance(node.ctx, ast.Load):
                return ast.Call(ast.Name(read_key, ast.Load()), [ast.Constant(node.id), node], [])
            return node
    # Count only assertions or local import probes actually reached by
    # the registered inline verifier. Ignore messages from imported code.
    seen = []
    def mark(kind):
        seen.append(kind)
    def emit(*values, **kwargs):
        builtins.print(*values, **kwargs)
        if registered() and values and isinstance(values[0], str):
            printed.add(values[0])
            if seen:
                passed.append(values[0])
    class Instrument(ast.NodeTransformer):
        def visit_Call(self, node):
            self.generic_visit(node)
            if (isinstance(node.func, ast.Name) and node.func.id == "report_case"
                    and len(node.args) == 2 and not node.keywords):
                node.func = ast.Call(ast.Name(select_key, ast.Load()), [node.func], [])
                node.args[1] = Condition().visit(node.args[1])
            return node
        def visit_Assert(self, node):
            if not any(isinstance(x, ast.Name) for x in ast.walk(node.test)):
                return node
            return [node, ast.parse("_verified('assert')").body[0]]
        def visit_Import(self, node):
            return [node, *[ast.parse("_local("+repr(alias.name)+")").body[0] for alias in node.names]]
        def visit_ImportFrom(self, node):
            return [node, ast.parse("_local("+repr(node.module)+")").body[0]]
    def local(name):
        source = getattr(sys.modules.get(name), "__file__", None)
        if source and os.path.realpath(source).startswith(os.getcwd()+os.sep):
            mark("import")
    tree = ast.fix_missing_locations(Instrument().visit(ast.parse(program)))
    namespace = dict(__name__="__main__", print=emit, _verified=mark, _local=local,
                     __builtins__=dict(vars(builtins), report_case=unbound))
    namespace.update({select_key: select, read_key: read})
    try:
        exec(compile(tree, "<registered-check>", "exec"), namespace)
    except AssertionError as error:
        if trial is None:
            raise
        trace = error.__traceback__
        while trace.tb_next:
            trace = trace.tb_next
        if trace.tb_frame.f_globals is namespace and any(
            isinstance(node, ast.Assert) and node.lineno == trace.tb_lineno for node in ast.walk(tree)
        ):
            trial["rejected"] = True
            return
        raise
    if reported:
        if (any(type(k) is not str or not k.strip() or type(v) is not bool or k in printed for k, v in reported)
                or len(dict(reported)) != len(reported)):
            raise ValueError("invalid or ambiguous case result")
        rows = [[k, "passed" if v else "failed"] for k, v in reported]
    failed = any(not v for _, v in reported)
    if trial is not None:
        trial["failed"] = [k for k, v in reported if not v]
        return
    if any(isinstance(n, ast.Assert) for n in ast.walk(tree)) and "assert" not in seen:
        sys.exit(int(failed))
    replay = not failed and ("assert" in seen or bool(reported)) and any(
        getattr(module, "__file__", None) and os.path.realpath(module.__file__).startswith("/tmp/app/")
        for module in tuple(sys.modules.values())
    )
    print("\n"+marker+json.dumps(dict(rows=rows if reported else [], passed=passed, replay=replay)), flush=True)
    sys.exit(1 if failed else 0 if replay else 3)


def main():
    guarded = int(sys.argv.pop(2))
    marker, source = sys.argv[1:3]
    cwd = Path.cwd().relative_to("/tmp/app")
    # Fork before loading any application modules. Re-extract the controller's
    # archive so writes made by the ordinary check cannot prime its challenge.
    helpers = {"__name__": "protected"}
    exec(source, helpers)
    reset = helpers["fixture_reset"](guarded)
    if not (child := os.fork()):
        run()
        sys.exit(1)
    status = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    if status:
        sys.exit(0 if status == 3 else 1)
    reset()
    with tempfile.TemporaryDirectory() as root:
        subprocess.run(["tar", "xf", "/input.tar", "-C", root], check=True)
        os.chdir(Path(root) / cwd)
        trial = dict(case="inline", hits=0)
        helpers["install_faults"](Path(root), {})["case"] = trial
        run(trial)
        print("\n"+marker+json.dumps(trial))


if __name__ == "__main__":
    main()
