"""Protected unittest driver. Runs via -IBc in the networkless candidate container only."""

import ast
import builtins
import dis
import hashlib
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


def oracle(path):
    return (path.name.startswith("test") or path.name.endswith("_test.py")
            or any(part in {"test", "tests"} for part in path.parts[:-1]))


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
        if oracle(relative):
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


def normal(marker, compare):
    # Fingerprint the oracle before importing candidate code. Include helpers
    # under tests/ even if a different branch of the test never imports them.
    root = Path("/tmp/app")
    sources = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
               for p in root.rglob("*.py") if oracle(p.relative_to(root)) and p.is_file()} if compare else {}
    rows = []

    class Cases(unittest.TextTestResult):
        identified = True

        def startTest(self, test):
            super().startTest(test)
            source = getattr(sys.modules.get(type(test).__module__), "__file__", None)
            if not source or os.path.relpath(source, root) not in sources:
                self.identified = False

        def addSuccess(self, test):
            super().addSuccess(test)
            rows.append([test.id(), "passed"])

        def rejected(self, test, err):
            # Ignore fixture failures and application assertions. Only count
            # assertions reached in the test body and raised from its oracle.
            method = getattr(test, getattr(test, "_testMethodName", ""), None)
            body, origin = False, None
            tb = err[2]
            while tb:
                frame = tb.tb_frame
                body |= frame.f_code is getattr(method, "__code__", None)
                if "__unittest" not in frame.f_globals:
                    origin = os.path.relpath(frame.f_code.co_filename, root)
                tb = tb.tb_next
            failed = (body and isinstance(err[1], AssertionError) and origin is not None
                      and (origin in sources if compare else oracle(Path(origin))))
            rows.append([test.id(), "failed" if failed else "error"])

        def addFailure(self, test, err):
            self.rejected(test, err)
            super().addFailure(test, err)

        def addSubTest(self, test, subtest, err):
            if err:
                self.rejected(test, err)
            super().addSubTest(test, subtest, err)

    sys.path.insert(0, os.getcwd())
    suite = unittest.defaultTestLoader.discover(".")
    result = unittest.TextTestRunner(resultclass=Cases, verbosity=2).run(suite)
    rows.extend([t.id(), "skipped"] for t, _ in result.skipped + result.expectedFailures)
    rows.extend([t.id(), "error"] for t, _ in result.errors)
    # Reject partial observations, including multiple failures in a single
    # method or failures in class setup which have no individual case ID.
    if len(rows) != result.testsRun or result.unexpectedSuccesses:
        rows = []
    fingerprint = None
    if compare and result.identified:
        fingerprint = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()
    print("\n" + marker + json.dumps(dict(rows=rows, digest=fingerprint)), flush=True)
    if not result.wasSuccessful():
        sys.exit(1)
    if result.skipped or result.expectedFailures or not rows:
        sys.exit(3)


def fixture_reset(guarded):
    """Only an independent challenge can credit the check for detecting a fault."""
    if not guarded:
        return lambda: None
    root = Path("/tmp/app")
    path = root.parent / "fixture.sqlite"
    pristine = path.read_bytes() if path.exists() else None

    def inventory():
        # Ignore access time. Include directories, symlinks and replacements.
        files = {}
        for p in (root, *root.rglob("*")):
            s = p.lstat()
            files[p] = (s.st_dev, s.st_ino, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        return files

    original = inventory()

    def reset():
        # Do not interpret a dirty check's failure as evidence against a fault.
        # Omit the second report so the controller returns inconclusive.
        allowed = {root} if pristine is None else {root, path}
        if (any(p.isdecimal() and int(p) not in (1, os.getpid()) for p in os.listdir("/proc"))
                or set(root.parent.iterdir()) - allowed or inventory() != original):
            print("Cannot isolate challenge after unregistered state changes.")
            sys.exit(0)
        if pristine is not None:
            path.unlink(missing_ok=True)
            with path.open("xb") as f:
                f.write(pristine)

    return reset


def main():
    guarded = int(sys.argv.pop(2))
    marker, settings, compare = sys.argv[1:4]
    sys.argv[:] = ["-c"]
    cwd = Path.cwd().relative_to("/tmp/app")
    # Fork before discovery. No application code or imported test state from the
    # original arm survives into the challenge. Both read the same immutable tar.
    reset = fixture_reset(guarded)
    child = os.fork()
    if child == 0:
        normal(marker, compare == "1")
        sys.exit(0)
    status = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    if status:
        sys.exit(0 if status == 3 else 1)
    reset()
    with tempfile.TemporaryDirectory() as temp:
        subprocess.run(["tar", "xf", "/input.tar", "-C", temp], check=True)
        os.chdir(Path(temp) / cwd)
        sys.path.insert(0, os.getcwd())
        reports = challenge(Path(temp), json.loads(settings))
        print("\n" + marker + json.dumps(reports))


if __name__ == "__main__":
    main()
