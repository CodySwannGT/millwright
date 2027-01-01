"""Record engine/enroll_inventory.relationships outputs for the Rust port's unit test.

Run from the repository root: python3 -I -B engine-rs/mw-engine/tests/vectors/enroll_inventory.py
Synthetic inputs only.
"""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "engine"))
from enroll_inventory import relationships  # noqa: E402


def pkg(**fields):
    return json.dumps(fields).encode()


CASES = {
    "selected_provider_evidence": {
        "service": {
            "web/package.json": pkg(dependencies={"@tenant/widgets": "^2", "unrelated": "*"}),
            "backend/go.mod": b"module team.dev/app\nrequire (\n team.dev/core v1.0.0 // indirect\n)\n",
            "tools/pyproject.toml": b'[project]\ndependencies=["Extras_Core[ui]>=1.0"]\n',
            "Cargo.toml": b'[dependencies]\nutil = {package="tenant-util", version="1"}\n',
        },
        "web": {"package.json": pkg(name="@tenant/widgets")},
        "backend": {"go.mod": b"module team.dev/core\ngo 1.23\n"},
        "packages": {"python/pyproject.toml": b'[project]\nname="extras-core"\n',
                     "rust/Cargo.toml": b'[package]\nname="tenant-util"\n'},
    },
    "workspace_and_internal": {"mono": {
        "package.json": pkg(workspaces={"packages": ["packages/*"]}),
        "packages/shared/package.json": pkg(name="shared"),
        "packages/client/package.json": pkg(name="frontend", devDependencies={"shared": "workspace:*"}),
        "Cargo.toml": b'[workspace]\nmembers=["lib","app"]\n[workspace.dependencies]\nlibrary={path="lib"}\nother="1"\n',
        "lib/Cargo.toml": b'[package]\nname="library"\n',
        "app/Cargo.toml": b'[dependencies]\nlibrary={path="../lib"}\n[dev-dependencies]\nlibrary={path="/abs"}\n[build-dependencies]\nlibrary={path=1}\n',
        "pyproject.toml": b'[tool.uv.workspace]\nmembers=["src/*"]\n',
    }},
    "ambiguous_and_unresolved": {
        "app": {
            "package.json": pkg(dependencies={"a": "1", "b": "workspace:*", "c": "file:../c", "d": "*",
                                              "e": "npm:@scope/real@^1", "f": "npm:plain", "g": "npm:@bad",
                                              "h": "", "i": 5, "j": "git#x"}),
            "go.mod": b"module org/app\nrequire org/lib v2.0.0\nreplace org/lib => ./vendor/lib\n",
            "pyproject.toml": b'[project]\ndependencies=["extras-helper>=1"]',
        },
        "first": {"package.json": pkg(name="a"), "go.mod": b"module org/lib",
                  "Cargo.toml": b'[package]\nname="d"\n'},
        "second": {"package.json": pkg(name="a"), "sub/package.json": pkg(name="b"),
                   "another/package.json": pkg(name="c"), "pyproject.toml": b'[project]\nname="extras"'},
        "scoped": {"package.json": pkg(name="@scope/real")},
        "plainer": {"package.json": pkg(name="plain")},
    },
    "invalid_documents": {"bad": {
        "a/package.json": b'{"name":"x","name":"y"}',
        "b/package.json": b'{"dependencies":{"q":"1","q":"2"}}',
        "c/package.json": b'\xef\xbb\xbf{"name":"bom"}',
        "d/package.json": b'\xff\xfe',
        "e/package.json": b'[1,2]',
        "f/package.json": b'{"dependencies":null}',
        "g/package.json": b'{"workspaces":{"packages":[1]}}',
        "h/package.json": b'{"workspaces":null,"name":"h-ok"}',
        "i/package.json": b'{"workspaces":"x"}',
        "j/Cargo.toml": b'a = {b = 1,}',
        "k/Cargo.toml": b'package = 1',
        "l/Cargo.toml": b'[[package]]\nname="x"',
        "m/Cargo.toml": b'[package]\nname=1979-05-27T07:32:00Z\n[dependencies]\nz={package=1}\ny={path=1979-05-27}\nx={git="u"}\nw={workspace=true}\nv=[1]\n',
        "n/pyproject.toml": b'[project]\ndependencies="x"',
        "o/pyproject.toml": b'[project]\ndependencies=[1]',
        "p/pyproject.toml": b'[project]\noptional-dependencies=[1]',
        "q/pyproject.toml": b'[project]\nname="Q.Name__x"\noptional-dependencies={a=["b[c] ; python_version<\'3\'", "c (>=1)", "d ~=1", " e", "f g", "h\\n", "i[j", "k[l]x"], b=["m"]}',
        "r/pyproject.toml": b'tool = 3',
        "s/pyproject.toml": b'[tool.uv]\nworkspace = []',
        "t/go.mod": b"module a\nmodule b\n",
        "u/go.mod": b"require (\n",
        "v/go.mod": b"module x\x1cy\nrequire\x1ca\x1cv1\n",
        "w/go.mod": b"module w // c\nrequire (\nx v1\ny 1\nz v2 extra\n)\nreplace (\nq => r\n)\nrequire q v1\nexclude x v1\n",
        "x/Cargo.toml": b'[workspace]\nmembers="x"',
        "y/package.json": b'{"name": "y", "dependencies": {"a": "1"}} x',
    }},
    "skipped_paths": {"r": {
        ".env/package.json": pkg(name="a"),
        "secrets/token/package.json": pkg(name="b"),
        "node_modules/x/package.json": pkg(name="c"),
        "a//package.json": pkg(name="d"),
        "./package.json": pkg(name="e"),
        "é/package.json": pkg(name="f"),
        "with space/package.json": pkg(name="g"),
        "x/" * 110 + "package.json": pkg(name="h"),
        "keys/server.pem/package.json": pkg(name="i"),
        "README.md": b"x",
        "big/package.json": b" " * (256 * 1024 + 1),
    }, "-bad": {"package.json": pkg(name="j")}},
    "limits": {
        "lots": {f"p{i}/Cargo.toml": b'[workspace]\nmembers=[]\n[package]\nname="n%d"\n' % i for i in range(20)},
        "user": {"package.json": pkg(dependencies={f"d{i}": "1" for i in range(5)})},
        "dep0": {f"x{i}/package.json": pkg(name=f"d{i}") for i in range(5)},
    },
}

many = {f"r{i:03d}": {"package.json": pkg(name=f"n{i}", dependencies={f"n{(i + 1) % 70}": "1"})}
        for i in range(70)}
CASES["many_repositories"] = dict(reversed(list(many.items())))
pairs = {"hub": {"package.json": pkg(dependencies={f"m{i}": "1" for i in range(140)})}}
pairs.update({f"m{i:03d}": {"package.json": pkg(name=f"m{i}")} for i in range(63)})
CASES["pair_limit"] = pairs

out = []
for name, sources in CASES.items():
    result = relationships(sources)
    out.append(dict(name=name, sources=[[repo, [[p, raw.hex()] for p, raw in files.items()]]
                                        for repo, files in sources.items()],
                    result=result, text=json.dumps(result)))
target = Path(__file__).with_suffix(".json")
target.write_text(json.dumps(out, indent=1) + "\n")
print(target, len(out))
