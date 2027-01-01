#!/bin/sh
# Compare Python and Rust on fresh homes for one ported module:
#   engine-rs/shadow/run.sh MODULE [--verbose]
# Every engine-rs/shadow/MODULE/*.jsonl runs on its own fresh home, step by step, with a fixed
# clock and seeded IDs. Fails unless every response and stored row is identical and Rust served
# every request for the module's own operations.
set -eu
module=$1; shift
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
cd "$here/.."
cargo build -q -p mw-shadow
work=$(mktemp -d "${TMPDIR:-/tmp}/mw-shadow-run.XXXXXX")
trap 'rm -rf "$work"' EXIT
status=0
for fixture in "$here/$module"/*.jsonl; do
  home="$work/$(basename "$fixture" .jsonl)/home"
  # Optional FIXTURE.clock: "wall" starts the fixed clock a day after the wall clock, for requests
  # that compare a lease with the wall clock (a claim, `current`); a number starts it there.
  base=1767000000
  if [ -f "${fixture%.jsonl}.clock" ]; then
    base=$(cat "${fixture%.jsonl}.clock")
    [ "$base" = wall ] && base=$(( $(date +%s) + 86400 ))
  fi
  mkdir -p "$home"; chmod 700 "$home" "$(dirname "$home")"
  # A fresh factory: setup, then one write so the writer fence and record exist.
  for q in '{"op":"setup","schema":1,"args":{}}' '{"op":"health","schema":1,"args":{},"request":"fresh-home"}'; do
    printf '%s' "$q" | MW_HOME="$home" MW_SHADOW_CLOCK=$base MW_SHADOW_SEED=fresh python3 -I -B "$here/python_entry.py" "$root/engine" >/dev/null
  done
  # Optional synthetic state no request can create (FIXTURE.seed.py, or seed.py for the module),
  # written through Python's own Context before the twins are copied.
  seed="${fixture%.jsonl}.seed.py"
  [ -f "$seed" ] || seed="$here/$module/seed.py"
  if [ -f "$seed" ]; then
    MW_HOME="$home" MW_SHADOW_CLOCK=$base MW_SHADOW_SEED=seed python3 -I -B "$here/python_entry.py" "$root/engine" --script "$seed" "$root" >/dev/null
  fi
  # Optional FIXTURE.twins: `home` runs both twins at one path; `seeded-home` gives each twin its
  # own copy of the seeded home at its original path, for paths the seed recorded (a project's Git
  # mirrors) that requests write to; any other line names an outside directory (made by the seed)
  # that each twin gets its own copy of, at the same path.
  twins=""
  if [ -f "${fixture%.jsonl}.twins" ]; then
    while IFS= read -r line; do
      case "$line" in
        "") ;;
        home) twins="$twins --same-path" ;;
        seeded-home) twins="$twins --twin-dir $(cd "$home" && pwd -P)" ;;
        *) twins="$twins --twin-dir $(cd "$line" && pwd -P)" ;;
      esac
    done < "${fixture%.jsonl}.twins"
  fi
  printf '%s ' "$(basename "$fixture")"
  # shellcheck disable=SC2086 # $twins is a list of flags and paths without spaces.
  if ! MW_SHADOW_BASE=$base "$root/target/debug/mw-shadow" --root "$root" --home "$home" --requests "$fixture" --owned "$module" --step $twins "$@"; then
    status=1
  fi
done
exit $status
