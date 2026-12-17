"""Offline snapshot tests. All declarations are untrusted and all outputs are suggestions."""

import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
try:
    from enroll_inventory import relationships
finally:
    sys.path.pop(0)


def package(**fields):
    return json.dumps(fields).encode()


class EnrollmentInventory(unittest.TestCase):
    def test_selected_provider_evidence(self):
        sources = {
            "service": {
                "web/package.json": package(dependencies={"@tenant/widgets": "^2", "unrelated": "*"}),
                "backend/go.mod": b"module team.dev/app\nrequire (\n team.dev/core v1.0.0 // indirect\n)\n",
                "tools/pyproject.toml": b'[project]\ndependencies=["Extras_Core[ui]>=1.0"]\n',
                "Cargo.toml": b'[dependencies]\nutil = {package="tenant-util", version="1"}\n',
            },
            "web": {"package.json": package(name="@tenant/widgets")},
            "backend": {"go.mod": b"module team.dev/core\ngo 1.23\n"},
            "packages": {"python/pyproject.toml": b'[project]\nname="extras-core"\n',
                         "rust/Cargo.toml": b'[package]\nname="tenant-util"\n'},
        }
        report = relationships(sources)
        self.assertEqual(report, relationships(dict(reversed(sources.items()))))
        self.assertTrue(report["advisory"])
        self.assertFalse(report["coverage"]["truncated"])
        self.assertEqual(report["coverage"]["invalid"], 0)
        pairs = {(edge["from"], edge["to"]): edge["evidence"] for edge in report["edges"]}
        self.assertEqual(set(pairs), {("service", name) for name in ("web", "backend", "packages")})
        self.assertEqual(pairs["service", "web"], [
            dict(kind="npm", source="web/package.json", target="package.json", section="dependencies")])
        self.assertEqual(pairs["service", "backend"], [
            dict(kind="go", source="backend/go.mod", target="go.mod", section="require")])
        self.assertEqual(pairs["service", "packages"], [
            dict(kind="cargo", source="Cargo.toml", target="rust/Cargo.toml", section="dependencies"),
            dict(kind="python", source="tools/pyproject.toml", target="python/pyproject.toml",
                 section="project.dependencies")])
        self.assertNotIn("@tenant/widgets", json.dumps(report))

    def test_workspace_and_internal_links(self):
        report = relationships({"mono": {
            "package.json": package(workspaces={"packages": ["packages/*"]}),
            "packages/shared/package.json": package(name="shared"),
            "packages/client/package.json": package(name="frontend", devDependencies={"shared": "workspace:*"}),
            "Cargo.toml": b'[workspace]\nmembers=["lib","app"]\n',
            "lib/Cargo.toml": b'[package]\nname="library"\n',
            "app/Cargo.toml": b'[dependencies]\nlibrary={path="../lib"}\n',
            "pyproject.toml": b'[tool.uv.workspace]\nmembers=["src/*"]\n',
        }})
        self.assertEqual(report["edges"], [])
        repo = report["repositories"]["mono"]
        self.assertEqual(repo["packages"], 3)
        self.assertEqual({r["kind"] for r in repo["workspaces"]}, {"npm", "cargo", "python"})
        self.assertEqual([r["target"] for r in repo["internal"]], ["lib/Cargo.toml", "packages/shared/package.json"])
        self.assertEqual(repo["internal"][1]["section"], "devDependencies")

    def test_ambiguous_and_unresolved(self):
        report = relationships({
            "app": {
                "package.json": package(dependencies={"a": "1", "b": "workspace:*", "c": "file:../c", "d": "*"}),
                "go.mod": b"module org/app\nrequire org/lib v2.0.0\nreplace org/lib => ./vendor/lib\n",
                "pyproject.toml": b'[project]\ndependencies=["extras-helper>=1"]',
            },
            "first": {"package.json": package(name="a"), "go.mod": b"module org/lib",
                      "Cargo.toml": b'[package]\nname="d"\n'},
            "second": {"package.json": package(name="a"), "sub/package.json": package(name="b"),
                       "another/package.json": package(name="c"), "pyproject.toml": b'[project]\nname="extras"'},
        })
        self.assertEqual(report["edges"], [])
        self.assertEqual(report["coverage"]["ambiguous"], 1)

    def test_alias_and_local_target(self):
        report = relationships({
            "cli": {"package.json": package(dependencies={"tool": "npm:@org/core@^3"}),
                    "Cargo.toml": b'[dependencies]\ncli={path="elsewhere"}',
                    "nested/Cargo.toml": b'[package]\nname="cli"'},
            "core": {"package.json": package(name="@org/core")},
            "unrelated": {"package.json": package(name="tool")},
        })
        self.assertEqual([(e["from"], e["to"]) for e in report["edges"]], [("cli", "core")])
        self.assertEqual(report["repositories"]["cli"]["internal"], [])

    def test_dense_graph_groups_evidence_and_caps_output(self):
        deps = {f"client{i}": "1" for i in range(20)}
        report = relationships({name: {"package.json": package(name=name, dependencies=deps,
                                devDependencies=deps, peerDependencies=deps, optionalDependencies=deps)}
                                for name in deps})
        self.assertTrue(report["coverage"]["truncated"])
        self.assertEqual(len(report["edges"]), 128)
        self.assertEqual(len({(e["from"], e["to"]) for e in report["edges"]}), 128)
        self.assertTrue(all(e["from"] != e["to"] and len(e["evidence"]) == 3 for e in report["edges"]))

    def test_bounded_and_redacted(self):
        manifests = {f"package{i}/package.json": package(name="linked" + str(i)) for i in range(530)}
        report = relationships({"client": {
            "package.json": package(name="client", scripts={"preinstall": "do-not-execute"},
                                    dependencies={"linked1": "https://user:private@invalid", "linked2": "1"}),
            ".aws/package.json": package(name="classified"),
            "credential-store/pyproject.toml": b'[project]\nname="hidden"',
            "vendor/other/package.json": package(name="linked2"),
            "deep/package.json": b"["*2000 + b"]"*2000,
            "dup/package.json": b'{"name":"one","name":"two"}',
            "big/pyproject.toml": b"x"*300000, "Cargo.toml": b"\xff",
            "other/package.json": b'{"dependencies":false}',
            "random/package.json": b'{"name":"missing"',
            "one/go.mod": b"module team/one\nmodule team/two",
        }, "packages": manifests})
        self.assertTrue(report["coverage"]["truncated"])
        self.assertEqual(report["coverage"]["invalid"], 6)
        self.assertEqual(report["coverage"]["skipped"], 3)
        self.assertEqual(report["coverage"]["manifests"], 512)
        self.assertEqual(len(report["repositories"]["packages"]["locations"]), 16)
        self.assertEqual(report["edges"][0]["evidence"][0]["target"], "package2/package.json")
        output = json.dumps(report)
        for fragment in ("do-not-execute", "private", "classified", ".aws", "credential-store", "linked1"):
            self.assertNotIn(fragment, output)
        self.assertLess(len(output), 4096)
