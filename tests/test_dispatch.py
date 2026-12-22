"""Check discovery, isolated dispatch and writer fencing through the installed runtime."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

from helper import Factory, ROOT


class Dispatch(unittest.TestCase):
    def run_engine(self, program, *args):
        subprocess.run([sys.executable, "-IBc", "import sys; sys.path.insert(0, sys.argv[1])\n" + program,
                        ROOT / "engine", *args], timeout=30, check=True)

    def test_all_owners_and_entry_points(self):
        self.run_engine("""
import core, operations
from unittest.mock import patch

all_ops = core.registry()
catalog = core.catalog()
assert len(all_ops) == sum(map(len, operations.HANDLERS.values()))
assert {m.__name__ for m, _ in all_ops.values()} == set(operations.HANDLERS)
request = object()
for op, (owner, description) in all_ops.items():
    assert catalog[op] == (owner.__name__, description)
    assert owner.OPS[op] == description and callable(owner.handle)
    with patch.object(owner, 'handle', return_value=op) as called:
        assert core.Context.call(request, op, {}) == op
        called.assert_called_once_with(request, op, {})
""")

    def test_verification_pins_dispatch_and_writer(self):
        self.run_engine("""
import core, delivery
inputs = delivery.plan(dict(policy={}, mirrors={}, inventory={}, managed=False))['inputs']
for name in ('operations.py', 'ops_writer.py', 'core.py'):
    assert inputs[name] == core.digest((core.ROOT / 'engine' / name).read_bytes())
""")

    def test_no_unrelated_imports_or_open_ended_lookup(self):
        f = Factory()
        self.addCleanup(f.close)
        self.run_engine("""
import os
os.environ['MW_HOME'] = sys.argv[2]
import controller
def call(name):
    return controller.invoke(dict(schema=1, op=name))
assert 'release.run' in call('help')['result']['operations']
assert 'delivery' not in sys.modules
assert call('status')['ok']
assert 'work' in sys.modules
assert 'delivery' not in sys.modules
assert call('delivery.handle')['reason'] == 'unknown_operation'
assert 'delivery' not in sys.modules
""", f.home)

    def test_read_and_write_still_require_writer(self):
        f = Factory()
        self.addCleanup(f.close)
        before = f("audit.verify")
        record = json.loads((f.home / "writer.json").read_text())
        location = Path(record["path"])
        backup = location.with_suffix(".offline")
        location.rename(backup)
        try:
            self.assertEqual(f.fail("status"), "WRITER_AUTHORITY_OFFLINE")
            self.assertEqual(f.fail("project.create", id="blocked"), "WRITER_AUTHORITY_OFFLINE")
        finally:
            backup.rename(location)
        self.assertEqual(f("audit.verify"), before)
        self.assertEqual(f("list", kind="project"), [])
