"""`millwright quality-gate` in Rust against its Python engine (#234).

The reference is `scripts/quality_gate.py`, which the command runs when the operator chooses Python, run under the
command's name. Both check small committed repositories and this checkout. Standard output and the
exit status must be identical. The script's tracebacks are replaced by one line, so a failure
compares only its status and output.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from helper import BIN, ROOT, needs, reproduced_python

PROG = "millwright quality-gate"
RUN = ("import sys; sys.path[:0] = [sys.argv[1]]; ref = sys.argv[2]; "
       "sys.argv = [sys.argv[3], *sys.argv[4:]]; "
       "exec(compile(open(ref, 'rb').read(), ref, 'exec'), {'__name__': '__main__', '__file__': ref})")
CHECKOUT = Path(os.environ.get("GITHUB_WORKSPACE") or ROOT)
FACT = '<!-- mw-fact: {"source":"package.json","pointer":"/version","equals":"%s"} -->\n'


class QualityGateEngines(unittest.TestCase):
    def setUp(self):
        python = reproduced_python()
        if python is None:
            self.fail("needs Python 3.14, the version the port reproduces: set MW_PYTHON314")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.env = dict(os.environ, PATH=f"{python}:{os.environ['PATH']}", COLUMNS="80",
                        GIT_CONFIG_NOSYSTEM="1", HOME=str(self.root))
        self.env.pop("MW_HOME", None)

    def repo(self, files, name="repo"):
        repo = self.root / name
        repo.mkdir()
        for path, content in files.items():
            target = repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, tuple):
                target.symlink_to(content[0])
            else:
                target.write_bytes(content if isinstance(content, bytes) else content.encode())
        git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True,
                                        env=dict(self.env, GIT_AUTHOR_NAME="a", GIT_AUTHOR_EMAIL="a@example.com",
                                                 GIT_COMMITTER_NAME="a", GIT_COMMITTER_EMAIL="a@example.com",
                                                 GIT_AUTHOR_DATE="2026-01-01T00:00:00Z",
                                                 GIT_COMMITTER_DATE="2026-01-01T00:00:00Z"))
        git("init", "-q", "-b", "main")
        if files:
            git("add", "-A")
            git("commit", "-q", "-m", "snapshot")
        return repo

    def case(self, *args, status=None):
        args = [str(a) for a in args]
        ref = subprocess.run(["python3", "-I", "-c", RUN, str(ROOT / "engine"),
                              str(ROOT / "scripts/quality_gate.py"), PROG, *args],
                             capture_output=True, env=self.env, timeout=600)
        rs = subprocess.run([BIN, "quality-gate", *args], capture_output=True, env=self.env, timeout=600)
        self.assertEqual((rs.returncode, rs.stdout.decode()), (ref.returncode, ref.stdout.decode()), args)
        if ref.returncode == 2:
            self.assertEqual(rs.stderr.decode().split("error:")[0], ref.stderr.decode().split("error:")[0])
        elif "Traceback" not in ref.stderr.decode():
            self.assertEqual(rs.stderr, ref.stderr, args)
        if status is not None:
            self.assertEqual(ref.returncode, status, (args, ref.stderr))

    def test_outcomes(self):
        self.case(self.repo({"main.py": "def write(out=None): return out\n", "package.json": '{"version":"1.0"}',
                             "AGENTS.md": FACT % "1.0", "ui/Cell.tsx": "const value: number = 7\n"}, "clean"),
                  status=0)
        self.case(self.repo({"main.py": "def write(out=[]): return out\n",
                             "ui/Cell.tsx": "const Edit=()=> <button><Icon/></button>\n"}, "errors"), status=1)
        self.case(self.repo({"main.py": "try: load()\nexcept Exception: pass\n",
                             "ui/Cell.tsx": "const text=<span style={{color:'#151515'}}/>\n",
                             "n\u00e9.py": "x = '\u2603'\n"}, "warnings"))
        self.case(self.repo({"package.json": '{"version":"2.0"}', "AGENTS.md": FACT % "1.0"}, "drift"), status=1)
        self.case(self.repo({"bytes.txt": b"\xff\xfe"}, "bytes"), status=1)
        self.case(self.repo({"a.md": "x\n", "link": ("a.md",)}, "link"), status=1)
        self.case(self.repo({}, "empty"), status=1)
        sub = self.repo({"dir/a.py": "x = 1\n"}, "sub")
        self.case(sub / "dir", status=1)
        self.case(self.root / "missing", status=1)

    @needs("a Millwright checkout: run from one, or name it in GITHUB_WORKSPACE", lambda: (CHECKOUT / ".git").exists())
    def test_checkout(self):
        """This checkout's own commit, as CI runs it (an installed copy checks the workspace)."""
        self.case(CHECKOUT, status=0)

    def test_shim(self):
        """The old script now runs the binary."""
        repo = self.repo({"main.py": "x = 1\n"})
        script = subprocess.run(["python3", "-I", "-B", str(ROOT / "scripts/quality_gate.py"), str(repo)],
                                capture_output=True, env=self.env, timeout=600)
        if (ROOT / "bin/millwright").is_file() or Path(BIN).resolve() == (ROOT / "target/release/millwright").resolve():
            rs = subprocess.run([BIN, "quality-gate", str(repo)], capture_output=True, env=self.env, timeout=600)
            self.assertEqual((script.returncode, script.stdout), (rs.returncode, rs.stdout))

    def test_usage(self):
        self.case("-h", status=0)
        self.case(status=2)
        self.case("a", "b", status=2)
        self.case("--root", "a", status=2)


if __name__ == "__main__":
    unittest.main()
