"""Exercise each real parser, including mixed inputs and unavailable tools."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))
try:
    import quality_packs as packs
    from core import Error
finally:
    sys.path.pop(0)


class QualityPacks(unittest.TestCase):
    def test_every_rule_has_a_positive_and_negative(self):
        observed = set()
        for pack in packs.PACKS:
            with self.subTest(pack=pack):
                evidence = packs.prove(pack)
                self.assertTrue(evidence["passed"])
                self.assertTrue(evidence["tool"])
                self.assertTrue(evidence["cases"])
                for case in evidence["cases"]:
                    self.assertNotEqual(case["good"], case["bad"])
                    self.assertTrue(case["clean"] and case["detected"])
                    (issue,) = case["observed"]
                    self.assertEqual(issue["rule"], case["rule"])
                    self.assertEqual(set(issue), {"rule", "line", "path", "message", "severity"})
                    self.assertIn(issue["severity"], ("warning", "error"))
                    self.assertGreater(issue["line"], 0)
                    observed.add(issue["rule"])
        self.assertEqual(observed, set(packs.RULES))

    def test_python_aliases_and_bound_values(self):
        code = b"""from subprocess import run as execute
db.execute(f"select * from {table} where id=?", (value,))
db.execute(f"update {table} set {column}={source_name} where id=?", (value,))
db.execute(f"select * from records where code='{value}'")
db.execute("delete from records where seq=%d" % sequence)
execute(["echo", supplied])
execute(f"echo {supplied}", shell=True)
label = "# noqa: F401"
async def cache(values={}):
    return values
"""
        found = packs.run("python", {"db.py": code, "wrong.ts": b"!"})
        self.assertEqual(
            [(i["line"], i["rule"]) for i in found],
            [(4, "py.sql-value"), (5, "py.sql-value"), (7, "py.dynamic-shell"), (9, "py.mutable-default")],
        )

    def test_python_against_controller_sources(self):
        body = {path.name: path.read_bytes() for path in (ROOT / "engine").glob("*.py")}
        self.assertIn("quality_packs.py", body)
        self.assertFalse([f for f in packs.run("python", body) if f["severity"] == "error"])

    def test_ruby_dispatch_real_syntax(self):
        source = b"""obj.send(:name)
obj.send :name
obj.send("name", payload)
obj.public_send(:'name')
obj.__send__("name".freeze)
obj.send(:"#{suffix}")
obj.send("update_#{field}")
obj&.public_send params[:field]
obj.send method_name, payload
# obj.send(action)
puts "obj.send(action)"
callbacks[:ready].(true)
"""
        findings = packs.run("ruby", {"lib/mixed.rb": source})
        self.assertEqual([f["line"] for f in findings if f["rule"] == "rb.dynamic-send"], [6, 7, 8, 9])

    def test_ruby_boundaries(self):
        source = b"""items.where.not("state = ?", state)
items.where("id IN (?)", ids)
items.where(id: params[:id])
items.where("id = #{id}")
items.find_by_sql(["select 1 where id = ?", id])
items.find_by_sql("select 1 where id = #{id}")
items.where('title = #{title}')
skip_before_action :signed_in, except: :delete
skip_before_action :signed_in, if: -> { admin? }
skip_before_action :signed_in, raise: false
skip_before_action :audit, { :only => :ping }
obj.to_unsafe_h
params[:entry].to_unsafe_h
params.require(:entry).permit(:label)
"""
        findings = packs.run("ruby", {"routes.rb": source})
        self.assertEqual(
            [(i["line"], i["rule"]) for i in findings],
            [
                (4, "rb.sql-value"),
                (6, "rb.sql-value"),
                (10, "rb.unscoped-skip"),
                (13, "rb.unfiltered-params"),
            ],
        )

    def test_ui_boundaries(self):
        files = {
            "src/record.view.tsx": b"""import type {Text} from 'react-native'
import { type Example } from '../fixtures/items'
import { useState as state } from 'react'
export const RecordView = () => {
  const [n] = state(0)
  return <button aria-label={label}><Icon /></button>
}""",
            "src/Record.test.tsx": b"import records from './fixtures/data'",
            "src/ui/Base.tsx": b"import {View} from 'react-native';const t = <View style={{color:'#fff'}}/>",
            "src/Profile.tsx": b"""import { Button as Tap, type Text } from 'react-native'
const Badge = (props:Props) => <button {...props}><Icon /></button>
const Edit = () => <button><EditIcon/>Edit</button>
const Add = () => <button><svg><title>Add</title></svg></button>
export function Row() {
  const [msg] = useMessage()
  const render = () => <b>{msg}</b>
  return <Tap title="confirm" />
}""",
            "src/color.tsx": b"const el = <i className='box bg-[#ffeedd]'/>",
            "src/link.tsx": b'const link = <IconButton aria-label="" />',
        }
        found = packs.run("react", files)
        self.assertEqual(
            [(i["path"], i["line"], i["rule"]) for i in found],
            [
                ("src/Profile.tsx", 1, "ui.native-boundary"),
                ("src/color.tsx", 1, "ui.raw-color"),
                ("src/link.tsx", 1, "ui.icon-label"),
                ("src/record.view.tsx", 5, "ui.view-hook"),
            ],
        )

    def test_typescript_declarations_and_parameter_decorators(self):
        samples = {
            "api.d.mts": b"export const LIMIT: number;",
            "app.ts": b"class Page { open(@Query() name: string){} }",
            "client.ts": b"const field = <string>value",
        }
        self.assertEqual(packs.run("react", samples), [])

    def test_tools_are_explicit_dependencies(self):
        # Real empty PATH, without replacing a parser with a test implementation.
        old = os.environ["PATH"]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                os.environ["PATH"] = tmp
                for pack, name in (("react", "app.tsx"), ("ruby", "app.rb")):
                    with self.assertRaises(Error) as denied:
                        packs.run(pack, {name: b""})
                    self.assertEqual(denied.exception.code, "pack_unavailable")
        finally:
            os.environ["PATH"] = old
        with self.assertRaises(Error) as invalid:
            packs.run("unknown", {})
        self.assertEqual(invalid.exception.code, "unsupported_pack")
        with self.assertRaises(Error) as encoding:
            packs.run("python", {"app.py": b"\xff"})
        self.assertEqual(encoding.exception.code, "pack_encoding")

    def test_source_and_config_are_not_executed(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "unexpected"
            value = repr(str(marker))
            node = f"require('fs').writeFileSync({value},'ran')"
            Path(directory, "babel.config.js").write_text(node)
            cases = {
                "react": ("client.tsx", node + ";const preview = <div/>"),
                "ruby": ("client.rb", "BEGIN { File.write(" + value + ", 'ran') }"),
                "python": ("client.py", "from pathlib import Path\nPath(" + value + ").touch()"),
            }
            for pack, (name, body) in cases.items():
                source = Path(directory, name)
                source.write_text(body)
                self.assertEqual(packs.run(pack, {str(source): source.read_bytes()}), [])
                self.assertFalse(marker.exists(), pack)
