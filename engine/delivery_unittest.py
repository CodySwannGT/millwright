"""Protected unittest driver. Runs via -IBc in the networkless candidate container only."""

import ast
import builtins
import dis
import importlib.machinery
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


def perturb(value):
    """Preserve shape so the consumer still has to detect an incorrect result."""
    if type(value) is bool:
        return not value
    if type(value) in (float, int):
        return value + 1
    if type(value) is str:
        return value + "!"
    if type(value) is bytes:
        return value + b"!"
    return value


def alternate(value, field, offset):
    if field:
        if type(value) is dict and type(value.get(field)) is int:
            return {**value, field: value[field] + offset}
        return value
    if offset:
        return value + offset if type(value) is int else value
    if type(value) in (list, tuple, dict):
        values = list(value.values() if type(value) is dict else value)
        changed = [perturb(item) for item in values]
        if any(x is not y for x, y in zip(changed, values)):
            return dict(zip(value, changed)) if type(value) is dict else type(value)(changed)
        return value
    return perturb(value)


def install_faults(root, bindings):
    """Instrument local Python function boundaries only in the challenge arm."""
    original = importlib.machinery.SourceFileLoader.get_code
    hook = "_observe_" + os.urandom(12).hex()
    scope = {}

    def observe(target, value):
        report = scope.get("case")
        if report is None:
            return value
        select, field, offset = bindings.get(report["case"].split(".")[-1], (None, None, None))
        if select and target != select:
            return value
        replacement = alternate(value, field, offset)
        if replacement is not value:
            report["hits"] += 1
            report.setdefault("target", target)
            if field:
                report["field"] = field
        return replacement

    class Returns(ast.NodeTransformer):
        def visit_Return(self, node):
            if node.value is not None:
                node.value = ast.Call(
                    func=ast.Name(id=hook, ctx=ast.Load()),
                    args=[ast.Constant(self.module + "." + self.function), node.value],
                    keywords=[],
                )
            return node

        def visit_FunctionDef(self, node):
            before = getattr(self, "function", "")
            self.function = node.name
            self.generic_visit(node)
            self.function = before
            return node

        visit_AsyncFunctionDef = visit_FunctionDef

    def instrument(loader, fullname):
        path = Path(loader.get_filename(fullname)).resolve()
        if not path.is_relative_to(root):
            return original(loader, fullname)
        relative = path.relative_to(root)
        # Leave the test oracle, its local helpers and fixture data untouched.
        # Discover uses the default unittest pattern (test*.py).
        if (path.name.startswith("test") or path.name.endswith("_test.py")
                or any(part in {"test", "tests"} for part in relative.parts[:-1])):
            return original(loader, fullname)
        code = ast.parse(loader.get_data(str(path)), filename=str(path))
        transformer = Returns()
        transformer.module = ".".join(relative.with_suffix("").parts)
        code = transformer.visit(code)
        return compile(ast.fix_missing_locations(code), str(path), "exec", dont_inherit=True)

    setattr(builtins, hook, observe)
    importlib.machinery.SourceFileLoader.get_code = instrument
    return scope


def challenge(root, bindings):
    scope = install_faults(root, bindings)
    reports = []

    def rejection(case, err, tb):
        if not case["hits"]:
            return
        # Inspect the operation that actually failed. A helper's explicit
        # "raise TypeError(...)" differs from arithmetic on an invalid result.
        while tb.tb_next:
            tb = tb.tb_next
        code = tb.tb_frame.f_code
        explicit = Path(code.co_filename).is_relative_to(root) and any(
            op.offset == tb.tb_lasti and op.opname == "RAISE_VARARGS" and op.arg
            for op in dis.get_instructions(code)
        )
        key = "detected" if isinstance(err, AssertionError) or explicit else "error"
        case[key] = type(err).__name__

    class Probes(unittest.TestResult):
        def startTest(self, test):
            super().startTest(test)
            case = dict(case=test.id(), hits=0)
            reports.append(case)
            invoke = test._callTestMethod

            def body(method):
                # Fixture initialization and cleanup cannot earn a detection.
                scope["case"] = case
                try:
                    return invoke(method)
                except unittest.SkipTest:
                    raise
                except Exception as err:
                    rejection(case, err, err.__traceback__)
                    raise
                finally:
                    scope.clear()

            test._callTestMethod = body

        def addSubTest(self, test, subtest, err):
            case = scope.get("case")
            if err and case:
                rejection(case, err[1], err[2])
            super().addSubTest(test, subtest, err)

    result = Probes()
    unittest.defaultTestLoader.discover(".").run(result)
    rejected = {test.id() for test, _ in result.errors + result.failures}
    for report in reports:
        name = report["case"]
        if report.get("error"):
            report["outcome"] = "runtime_error"
        elif report.get("detected") and any(key == name or key.startswith(name + " ") for key in rejected):
            report["outcome"] = "detected"
        else:
            report["outcome"] = "survived" if report["hits"] else "not_exercised"
    return reports


def main():
    marker, settings = sys.argv[1:3]
    sys.argv[:] = ["-c"]
    cwd = Path.cwd().relative_to("/tmp/app")
    # Fork before discovery. No application code or imported test state from the
    # original arm survives into the challenge. Both read the same immutable tar.
    child = os.fork()
    if child == 0:
        passed = []

        class Cases(unittest.TextTestResult):
            def addSuccess(self, test):
                super().addSuccess(test)
                passed.append(test.id())

        sys.path.insert(0, os.getcwd())
        suite = unittest.defaultTestLoader.discover(".")
        result = unittest.TextTestRunner(resultclass=Cases, verbosity=2).run(suite)
        if not result.wasSuccessful():
            sys.exit(1)
        if result.skipped or result.expectedFailures or len(passed) != result.testsRun:
            sys.exit(3)
        print("\n" + marker + json.dumps(passed), flush=True)
        sys.exit(0)
    status = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    if status:
        sys.exit(0 if status == 3 else 1)
    with tempfile.TemporaryDirectory() as temp:
        subprocess.run(["tar", "xf", "/input.tar", "-C", temp], check=True)
        os.chdir(Path(temp) / cwd)
        sys.path.insert(0, os.getcwd())
        reports = challenge(Path(temp), json.loads(settings))
        print("\n" + marker + json.dumps(reports))


if __name__ == "__main__":
    main()
