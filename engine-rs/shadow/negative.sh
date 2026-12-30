#!/bin/sh
# Negative controls for mw-shadow: each must FAIL. Run after changing the comparison tool:
#   engine-rs/shadow/negative.sh
# (Engineering's broader challenge set lives outside the repository; keep these in step with it.)
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
cd "$here/.."
cargo build -q -p mw-shadow
bin="$here/../target/debug/mw-shadow"
work=$(mktemp -d "${TMPDIR:-/tmp}/mw-shadow-neg.XXXXXX")
trap 'rm -rf "$work"' EXIT
home="$work/h/home"; mkdir -p "$home"; chmod 700 "$home" "$work/h"
for q in '{"op":"setup","schema":1,"args":{}}' '{"op":"health","schema":1,"args":{},"request":"fresh-home"}'; do
  printf '%s' "$q" | MW_HOME="$home" MW_SHADOW_CLOCK=1767000000 MW_SHADOW_SEED=fresh python3 -I -B "$here/python_entry.py" "$root/engine" >/dev/null
done
reqs="$work/r.jsonl"; printf '%s\n' '{"op":"record","schema":1,"args":{"kind":"system","id":"instance"}}' > "$reqs"
fails=0
expect_fail() {
  name=$1; shift
  if "$@" >"$work/out" 2>&1; then echo "NOT REFUSED: $name"; cat "$work/out"; fails=1; else echo "refused: $name"; fi
}
# Python prints a valid reply, then exits 7.
cat > "$work/exit7.py" <<PY
import runpy, sys
try:
    runpy.run_path("$here/python_entry.py", run_name="__main__")
finally:
    sys.stdout.flush()
    import os; os._exit(7)
PY
expect_fail "python exits 7 after a valid reply" env MW_SHADOW_PYTHON_ENTRY="$work/exit7.py" "$bin" --root "$root" --home "$home" --requests "$reqs"
# Python prints JSON null.
printf 'print("null")\n' > "$work/null.py"
expect_fail "python answers null" env MW_SHADOW_PYTHON_ENTRY="$work/null.py" "$bin" --root "$root" --home "$home" --requests "$reqs"
# --owned without a module, and --owned with no request of that module.
expect_fail "--owned without a module" "$bin" --root "$root" --home "$home" --requests "$reqs" --owned
expect_fail "--owned with nothing of that module served" "$bin" --root "$root" --home "$home" --requests "$reqs" --owned operations
# Stored text bytes differ only by invalid UTF-8 vs its replacement character.
cp -R "$home" "$work/bad"
python3 - "$work/bad/state.db" <<'PY'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1]); db.execute("insert into records values('t','x',CAST(X'7B2261223A22FF227D' AS TEXT))"); db.commit()
PY
python3 - "$home/state.db" <<'PY'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1]); db.execute("insert into records values('t','x',?)", ('{"a":"\ufffd"}',)); db.commit()
PY
echo "(the byte control compares two homes directly)"
expect_fail "U+FFFD vs invalid FF in stored text" "$bin" --compare-homes "$home" "$work/bad"
# The control set itself must be sane: a clean run passes.
"$bin" --root "$root" --home "$home" --requests "$reqs" >/dev/null && echo "clean run passes"
exit $fails
