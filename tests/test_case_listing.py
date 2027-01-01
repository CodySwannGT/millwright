"""Every test module runs exactly the cases its classes define.

Release coverage lists the cases of a test module by reading its class bodies, without running any of it, and
refuses a release whose installed suite ran a case it could not list or left a listed case out. A module whose
load_tests runs an inherited case under another class, or drops one, fails here first, on the pull request.
"""
import ast
import importlib
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def listed(path):
    """The cases the release check reads: test methods defined in the body of a top-level class."""
    return {f"{path.stem}.{cls.name}.{method.name}"
            for cls in ast.parse(path.read_bytes()).body if isinstance(cls, ast.ClassDef)
            for method in cls.body if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
            and method.name.startswith("test")}


def loaded(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from loaded(test)
        else:
            yield test.id()


class Listing(unittest.TestCase):
    def test_every_module_runs_exactly_the_cases_its_classes_define(self):
        loader = unittest.TestLoader()
        modules = sorted(HERE.glob("test*.py"))
        self.assertIn(Path(__file__).resolve(), modules)
        for path in modules:
            with self.subTest(module=path.stem):
                ran = list(loaded(loader.loadTestsFromModule(importlib.import_module(path.stem))))
                self.assertEqual(len(ran), len(set(ran)), "a case runs twice")
                self.assertEqual(set(ran) ^ listed(path), set(), "run and listed cases differ")

    def test_a_case_run_under_another_class_is_noticed(self):
        source = ("import unittest\n"
                  "class A(unittest.TestCase):\n"
                  "    def test_one(self): pass\n"
                  "class B(A):\n"
                  "    pass\n"
                  "def load_tests(loader, *_):\n"
                  "    return unittest.TestSuite([A('test_one'), B('test_one')])\n")
        path = Path(self.enterContext(__import__("tempfile").TemporaryDirectory())) / "test_probe.py"
        path.write_text(source)
        namespace = {"__name__": "test_probe"}
        exec(compile(source, str(path), "exec"), namespace)
        module = type(importlib)("test_probe")
        module.__dict__.update(namespace)
        ran = set(loaded(unittest.TestLoader().loadTestsFromModule(module)))
        self.assertEqual(ran - listed(path), {"test_probe.B.test_one"})


if __name__ == "__main__":
    unittest.main()
