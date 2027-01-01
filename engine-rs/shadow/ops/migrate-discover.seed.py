"""Lisa checkouts, owner exports and control files for migrate-discover.jsonl."""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from lisa_fixture import FILES, INITIAL, clean, context, control, fresh, put, repo, template  # noqa: E402

fresh()
legacy = repo("legacy", {
    ".husky/pre-push": (template("husky"), 0o755),
    ".husky/pre-push.local": 'LINT="./scripts/lint.sh"\nsh $LINT\nsh ${MISSING}\nnpx lisa check\neval "$X"\n',
    "scripts/lint.sh": "#!/bin/sh\necho lint\n",
    "package.json": template("install"),
    ".github/workflows/ci.yml": "jobs:\n  a:\n    steps:\n"
        "      - uses: actions/checkout@0123456789abcdef0123456789abcdef01234567\n"
        "      - uses: org/lisa/actions/x@v1\n      - uses: 'org/LISA@v2' \n",
    "CLAUDE.md": "Use Lisa for checks.\nnothing here\n_lisaManaged: true\n",
    ".claude/settings.json": '{"hooks": {}}\n',
    ".lisa/records.json": json.dumps([{"id": "r1", "state": "open", "extra": 1}, "skip",
                                      {"id": "r2", "type": "note", "links": ["a"]}]),
    ".lisa/plugins.json": json.dumps({"scoped": ["@codyswann/lisa"], "shared": []}),
    ".eslintrc.json": json.dumps({"rules": {"no-console": "error", "eqeqeq": ["warn", "always"]}}),
    "src/app.ts": "export const x = 1;\n",
    "lisa-notes.txt": "legacy\n",
    "deploy-local.sh": "sh scripts/lint.sh\n",
    ".npmrc": "offline=true\n",
}, untracked={"notes.txt": "untracked\n"})
os.symlink("notes.txt", legacy / "link")
os.symlink("src", legacy / "linked")
put(legacy, "node_modules/lisa/package.json", json.dumps({"name": "lisa", "version": "8.10.23"}))
put(legacy, ".git/hooks/pre-commit", "#!/bin/sh\nexit 0\n", 0o755)
clean("clean")
exports = FILES / "exports"
exports.mkdir()
(exports / "husky").write_bytes(template("husky"))
(exports / "other-husky").write_bytes(b"#!/bin/sh\nsomething else\n")
(exports / "plugins.json").write_text(json.dumps({"shared": ["lisa-plugin"]}))
(exports / "gitconfig").write_text("[include]\n\tpath = elsewhere\n[core]\n\thooksPath = .husky\n")
(exports / "receipt.json").write_text(json.dumps({"version": "8.10.23"}))
control("legacy.json", INITIAL)
control("clean.json", INITIAL)
control("drain.json", dict(INITIAL, leases=["l-1"], routes=["r-1"]))
control("broken.json", "{not json")
control("list.json", "[1, 2]")
c = context()
c.put("grant", "g-nourl", dict(kind="migration"))
c.unlock()
c.close()
