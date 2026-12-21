"""Read-only intent observation against disposable committed local sources."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
try:
    import intent_sources as sources
    from core import Error
finally:
    sys.path.pop(0)


def selector(path="policy.json", repo="office", **kwargs):
    return dict(repo=repo, path=path, **(kwargs or dict(pointer="/hours")))


def field(*entries, kind="integer"):
    return dict(label="Notice period", type=kind, sources=list(entries))


class IntentSources(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "checkout"
        self.root.mkdir()
        self.git("init", "-b", "main")
        self.project = dict(mirrors={"office": str(self.root)}, branch="main")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", self.root, "-c", "user.name=Test", "-c", "user.email=test@localhost",
             "-c", "core.hooksPath=/dev/null", *args],
            env=dict(PATH=os.environ["PATH"], HOME=str(self.base), GIT_CONFIG_NOSYSTEM="1",
                     GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="file"),
            stderr=subprocess.DEVNULL, text=True,
        ).strip()

    def commit(self, files):
        for name, body in files.items():
            path = self.root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(body if isinstance(body, bytes) else body.encode())
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def test_pin_and_projection(self):
        rev = self.commit({
            "policy.json": '{"hours":24,"unused":"do not emit","calendar":[{"a/b~":false}]}',
            "ui/notice code.py": 'raise Exception("never execute")\nnotice = +36; # do not emit\n',
            "ui/name.txt": "Theme: Dark orange\r\n",
        })
        mirror = self.base / "client.git"
        self.git("clone", "-q", "--bare", "--no-local", ".", str(mirror))
        self.project["mirrors"]["portal"] = str(mirror)
        self.project["repos"] = {"office": str(self.base / "never-use-this")}
        fields = dict(
            hours=field(selector(), selector("ui/notice code.py", repo="portal", before="notice = ", after=";")),
            late=field(selector(pointer="/calendar/0/a~1b~0"), kind="boolean"),
            theme=field(selector("ui/name.txt", before="Theme: ", after=""), kind="string"),
        )
        (self.root / "policy.json").write_text('{"hours":99}')
        self.git("add", "policy.json")
        prior = self.git("status", "--porcelain")
        rows = sources.observations(self.project, fields)
        self.assertEqual([r["value"] for r in rows], [24,36,False,"Dark orange"])
        self.assertEqual({r["revision"] for r in rows}, {rev})
        original = self.git("show", rev + ":policy.json")
        self.assertEqual(rows[0], dict(field="hours", repo="office", path="policy.json", revision=rev,
                                       content=sources.digest(original.encode()), value=24))
        self.assertNotIn("do not emit", json.dumps(rows))
        self.assertEqual(self.git("status", "--porcelain"), prior)
        next_rev = self.commit({"policy.json": '{"hours":48}'})
        rows = sources.observations(self.project, fields)
        self.assertEqual([r["revision"] for r in rows], [next_rev, rev, next_rev, next_rev])
        self.assertEqual(rows[0]["value"], 48)
        self.assertEqual(rows[2]["gap"], "absent")

    def test_skips(self):
        (self.root / "link").symlink_to(self.base / "outside")
        (self.base / "outside").write_text('{"hours":777}')
        names = ["link", ".env.local", "private.key", "bin", "bad", "large", "missing"]
        self.commit({
            ".env.local": '{"hours":999}', "private.key": '{"hours":888}',
            "bin": b"a\0b", "bad": b"\xff", "large": b" " * (sources.MAX_FILE+1),
        })
        self.project["mirrors"]["broken"] = str(self.base / "absent")
        self.project["mirrors"]["redirect"] = str(self.base / "redirect")
        (self.base / "redirect").symlink_to(self.root)
        specs = [selector(n) for n in names] + [selector(repo=r) for r in ("unavailable", "broken", "redirect")]
        rows = sources.observations(self.project, dict(lead=field(*specs)))
        self.assertEqual([r["gap"] for r in rows], ["skipped"]*5 + [
            "source_budget", "absent", "missing_repository", "source_unavailable", "source_unavailable"])
        self.assertTrue(all("value" not in r for r in rows))
        self.assertIsNone(rows[-1]["revision"])

    def test_malformed_and_ambiguous(self):
        self.commit({
            "conflict": "cutoff:24! cutoff:12!",
            "twice": "cutoff:24!\ncutoff:24!",
            "broken": "cutoff:24\n!",
            "absent": "other:24!",
            "bool": "flag=FALSE",
            "literal": "72 hours",
            "duplicate.json": '{"hours":24,"hours":12}',
            "bad.json": '{"hours":NaN}',
            "bool.json": '{"hours":true}',
            "text.json": '{"hours":"24"}',
            "deep.json": "["*5000 + "]"*5000,
        })
        entries = [selector(p, before="cutoff:", after="!") for p in ("conflict","twice","broken","absent")]
        entries.extend(selector(p+".json") for p in ("duplicate","bad","bool","text","deep"))
        rows = sources.observations(self.project, dict(hours=field(*entries),
            flag=field(selector("bool", before="flag=", after=""), kind="boolean"),
            literal=field(selector("literal", before="", after=" hours"))))
        self.assertEqual([r["gap"] for r in rows[:-2]], ["ambiguous","ambiguous","invalid","absent"]+["invalid"]*5)
        self.assertIs(rows[-2]["value"], False)
        self.assertEqual(rows[-1]["value"], 72)

    def test_scoped_paths_and_branch(self):
        self.commit({"service/rule.py": "return seconds >= 12 * 3600\n",
                     "service/*.py": "return seconds >= 36 * 3600\n",
                     "config": 'region = "north"\n'})
        self.git("checkout", "-qb", "other")
        self.commit({"service/rule.py": "return seconds >= 99 * 3600\n"})
        selected = [selector(p, before="seconds >= ", after=" * 3600")
                    for p in ("service/rule.py", "service/*.py")]
        rows = sources.observations(self.project, {
            "hours": field(*selected),
            "region": field(selector("config", before='"', after='"'), kind="string"),
        })
        self.assertEqual([r["value"] for r in rows], [12,36,"north"])
        with self.assertRaises(Error):
            sources.observations(self.project, {"x"+str(i):field(*selected) for i in range(65)})

    def test_validation(self):
        sources.validate(dict(type="integer",label="A"))
        self.assertEqual(sources.observations({}, {"no-source":field()}), [])
        for item in [None, {}, dict(type="integer",label=" "), field(kind="float"),
                     field(selector(),kind=[]), field(*([selector()]*17)), field(selector(repo="bad/alias")),
                     field(selector(pointer="key")), field(selector(pointer="/key~9")),
                     field(selector(before="a",after="b",pointer="/key")), field(selector(before="a")),
                     field(selector(before="",after="")),field(selector(before="a\n",after="b")),
                     *[field(selector(name)) for name in ("", "../a", "/tmp/x", "x/../../a", "a/.git/config","a\x00")]]:
            with self.subTest(item=item), self.assertRaises(Error) as failure:
                sources.validate(item)
            self.assertEqual(failure.exception.code,"invalid_intent_source")
        for kind, value in [("integer", True), ("boolean", 0), ("string", " "), ("string", "line\n"),
                            ("string","a"*513), ("integer",1<<53), ("integer", 2.0), ("null",None)]:
            self.assertFalse(sources.valid(kind, value))
        for kind, value in [("integer",-23),("boolean",False),("string","Équipe A")]:
            self.assertTrue(sources.valid(kind,value))
