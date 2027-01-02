# Porting the engine to Rust

Issue #234. The Python engine (`engine/*.py`) is the reference. Each Python module becomes one Rust
module in `mw-engine/src/ops/`, translated faithfully: the same functions, the same order of checks,
the same error codes and messages, the same records, events and receipts, byte for byte. Do not
redesign while porting; improvements come after the switch, as ordinary reviewed changes.

## Layout

All crates are members of the root workspace and share its one `Cargo.lock`; the shipped binary
links `mw-engine`, and `cargo test -p mw-engine` resolves the same versions the release builds.

- `crates/mw-core`: pure canonical JSON, SHA-256, Python float repr, chain checks.
- `engine-rs/mw-store`: `Store`, the port of `core.Context`: `get`, `need`, `all`, `put`, `delete`,
  `event`, `blob`, `read_artifact`, `lock`, `unlock`, `checkpoint` (Python's `c.commit()`),
  `wake_by`, `db()` for direct SQL, `home`, `root`, `instance`, `actor`, `role`, `request`,
  `snapshot`, `poll`, `recheck`, `observe_storage`. Also `now`, `uid`, `safe`, `require`, `Error`.
- `engine-rs/mw-engine`: `invoke` (the port of `controller.invoke`; `dispatch` is the same and says
  why Rust declined), `call` (the port of
  `Context.call`), `py` (Python semantics), `ops/` (one file per Python module).
- `engine-rs/mw-shadow`: runs a request file against twin copies of a home, Python on one and Rust
  on the other, and compares every response and every stored row.

## Rules for a faithful port

1. **One owner, one file.** `engine/work.py` becomes `ops/work.rs`. Helpers private to a module stay
   in its file. Shared helpers used by many modules go where Python has them (`delivery_checks.py`
   becomes `ops/delivery_checks.rs` even though it owns no operations).
2. **Register the owner** in `ops/mod.rs` with `OPS` (its table in `engine/operations.py`), `CALLS`
   (every operation it reaches with `c.call(...)`, directly or through helpers it calls) and
   `handle`. Rust serves an operation only when its whole call closure is in Rust.
3. **Errors.** `require(cond, code, message)` is `mw_store::require`. A Python built-in exception
   that escapes (KeyError for a missing argument, TypeError, ValueError, OSError...) is
   `Error::raised("KeyError")`: the controller reports its type name exactly as Python does.
4. **Fallback, only before effects.** `Error::new(FALLBACK, ...)` makes the whole request roll back
   and go to Python. Use it only before any effect outside the database (files, processes,
   network), for inputs Rust cannot represent exactly. Never after an external effect.
5. **Python semantics** (`crate::py`):
   - dicts keep insertion order (`preserve_order`); remove keys with `shift_remove`, never
     `remove` or `swap_remove`;
   - truthiness `py::truthy`, equality `py::eq` (1 == 1.0 == True), ordering `py::cmp`, stable
     `py::sort_by_key`;
   - `str()`/`repr()` and f-strings of values: `py::str`, `py::repr`, `py::number`;
   - `json.dumps` with its defaults or options: `py::dumps`; stored and hashed JSON:
     `mw_core::canonical` / `mw_core::digest`;
   - `round`: `py::round`, `py::round_int`; `//` and `%`: `py::floordiv`, `py::modulo`;
   - string slicing and `len` count code points: `py::slice`, `py::len`;
   - integers and floats stay distinct: `1` is not `1.0`; `/` always gives a float.
6. **Clock and randomness.** Use `mw_store::now()` and `mw_store::uid()`. Where Python calls
   `time.time()` or `secrets` directly, keep that behavior, and note it in a comment so the
   comparison fixtures can avoid depending on it.
7. **Processes, files and network** behave the same: same commands and arguments, same
   environment, same file modes (0600 files, 0700 directories), same atomic writes
   (`mw_store::write_private`), same timeouts.
8. **No new dependencies** without a note in the module header saying why. Prefer the standard
   library. `regex` is acceptable for Python `re` with the same patterns (check anchors: Python
   `re.match` anchors at the start only, `re.fullmatch` at both ends).
9. **Lints.** `cargo fmt --all`, `cargo clippy -p mw-store -p mw-engine -p mw-shadow --all-targets
   -- -D warnings` and `cargo test -p mw-store -p mw-engine -p mw-shadow` must pass.

## Calls into modules that are not ported yet

Python modules import each other inside functions, so a module often calls code that is not in
Rust yet. Call `crate::pending("module.function")` there (it returns an error that sends the whole
request to Python) and keep porting. Replace each `pending` when its module lands. A `pending`
must be reached before any effect outside the database (files, Git, the network, a credential
use): the binary then hands the request to Python, which repeats it from the start. Where that
cannot hold, port the call instead; the same rule applies to `FALLBACK` errors.

## How the binary serves requests

`millwright` (src/engine.rs) calls `mw_engine::dispatch` in its own process for every controller
request: per-request CLI calls, the `serve` socket controller and its 5-second poll. When Rust
declines, the unchanged `engine/controller.py` serves the request. `millwright embed ...` calls
`ops::embedded::serve` and falls back to `engine/embedded.py` the same way.

- `millwright engine --set python` (a private `NAME.engine.json` beside the home, read at every request;
  docs/engine.md), or `MW_ENGINE=python` for one process, sends everything to Python, as before the switch.
- The landing stage (`mw_engine::stage`, LANDING.md) decides what can run Rust at all: owners serve only
  when their group is on, and each entry point outside `dispatch` (`engine::rust`) only when its group is.
  In the first stage every request goes straight to `controller.py`, with nothing recorded.
- A fallback after the request committed fails closed (`fallback_after_effect`, or
  `routed_after_effect`): Python never runs it a second time.
- Before the first in-process request the binary sets what `controller.py` sets: umask 077 (Git and
  other children inherit it), `MW_HOME` in the environment and standard input at end of file.
- Each fallback of an owner request appends `{"at", "op", "reason", "release"}` to
  `NAME.engine-fallbacks.jsonl` (0600) beside the home, e.g. `~/.millwright.engine-fallbacks.jsonl`.
  Never inside the home: retirement refuses files it does not own (`UNOWNED_MATERIAL`). Reasons are `Decline::code()`: `unported`, `timer`,
  `restricted`, `python_only`, `store_...`, `pending`, `inexact`, `malformed`, `routed_MODULE`,
  `staged` and `held` (an owner whose landing stage is not on yet, at the start or partway)
  (below), and `panic` for an
  engine panic (reported to the caller as an interrupted operation). Worker and token requests are
  not recorded. Count them with
  `jq -r '"\(.op) \(.reason)"' ~/.millwright.engine-fallbacks.jsonl | sort | uniq -c`.
- `tests/engine_switch.rs` compares the built binary with `MW_ENGINE=python` on twin homes.
- A new operation stays with Python (reason `unported`) until its owner lists it. After a merge
  from main, `tools/pin-sources.py` names each port whose Python changed: port the change, or
  route it. Routing is the standing policy until step 6 for a change too large to port before the
  merge ships: every path that would reach the change hands the request to Python before any
  effect, with `mw_engine::routed("MODULE")` (fallback reason `routed_MODULE`, so the fallback
  file and the shadow runs count how often Python still serves it), and
  `pin-sources.py --route engine/MODULE.py WHAT` records it in `engine-rs/routed.json`.
  `mw_engine::ROUTED` lists the same modules (`sources.rs` checks both). If a routed path is
  reached after an effect, the request fails with `routed_after_effect` instead of running twice.
- **`engine-rs/routed.json` is the step-6 blocker list.** Step 6 cannot start while any entry
  remains. An entry goes stale, and `pin-sources.py` fails, when its Python file changes again, so
  nothing drifts in silence. Port the routed modules in order of how often they fire, then re-pin
  each file, which drops its entry. Since 1.40.60 (the merge of main at 1.40.61): `reach`
  (another machine), `ticket_prepare`, `ticket_voice` and `guardrail_look` (their agent runs and
  schedules; their checks, summaries and blockers are ported). `guardrail.correct` and the
  kept-corrections logic (engine/guardrail_corrections.py) are ported. `knowledge` was routed
  from then until its port at 1.40.62: prose, credential_text and known (the index, `renew`,
  search, brief and `ontology.ask`).
  The merge of main at 1.40.63 ported the issue lists a project trusts (`trackers`, in full), the
  faults a working agent notices (`ticket_notice`, in full), word forms in search (`prose.forms`)
  and the readers of the host's kept settings (`host_settings.current`, `leads`, `cite`,
  `observe`, with the `host` evidence and `runs` of `guardrail_answers`). It routed `host_settings`
  (reading the host: `tick` when `schedule` would read, and `guardrail.look` is Python's),
  `outside` (every `outside.*` operation; an `outside:` token is a restricted caller) and `intake`
  (every `intake.*` operation, for its access and tool questions, said sources and the project's
  past). `ticket_prepare` and `ticket_voice` were routed again for their new run and move paths;
  their summary, blocker and label checks are ported.
  The merge of main at 438ade75 routed nothing new. It ported in full the factory's own tickets
  on the team's issue list (`ticket_issue`: the `open` switch of `tell`, the issue, its mark, and
  the ticket it connects to), the count of people's time (`ticket_people`, shown by `start.show`),
  work that was cut off (`cut_off`: `why`, its sign of life `pulse`, `idle` and `resume`), and a
  check on top of a ticket that has not landed yet (`delivery_stack`, with `stack`, `settled` and
  `movable` in `work`). A `stacked` error carries its saved draft in `mw_store::Error::checkpoint`.
  `worker_io.exchange` tells a run that the machine slept through (`stale_attempt`) from one that
  took too long. `ticket_prepare` and `ticket_voice` were routed again at their new digests: the
  new reasons of `ticket_prepare` belong to its run, and `ticket_voice`'s `save`, `unmoved` and
  the `open` validation are ported.
  `intake` was ported in full after 1.40.64, with the project's past (engine/intake_past.py:
  `numbers`, `address`, `changes`, `view` and `intake.past`). A remote whose bracketed host
  Python accepts and Rust cannot check (an IPvFuture address), or whose host is not ASCII,
  declines before any effect: `intake.repair` reads the past before it writes a file.
  `outside` was ported in full after 1.40.64: the owner's `outside.allow`, `list` and `revoke`,
  and the places' own `outside.projects`, `ask`, `tickets` and `open`. `dispatch` serves an
  `outside:` token as `controller.py` does (`outside.authorize` before anything is read, a
  snapshot for its questions without a request ID, `outside.used` after the answer); other
  restricted callers but inspectors still decline. A key is `secrets.token_hex(32)`:
  `mw_store::key_hex32`, which shadow builds draw from two seeded IDs, as
  `shadow/python_entry.py` pins Python's. `_visible` reads `unicodedata.category` from
  `pylib/category.rs`, generated by `tests/vectors/unicode_tables.py`.
  `host_settings` was ported in full after 1.40.64: `read` (the branch and its rules through
  `github_actions`, what a rule needs before a merge, who may skip a check, the approvals),
  `refresh` and `schedule`, which the Rust `tick` runs where Python's does. `guardrail.look`, which
  calls `refresh`, stays with `guardrail_look`. `tick` itself is still Python's at `dispatch`, so
  twin tests, not the shadow, compare `read`, `refresh` and `schedule` with Python on the same
  GitHub replies.
  `reach` was ported in full after 1.40.64: `configure` (`worker.reach`), `connection`, `job`
  (its archive is `delivery_checks::tar_tree`), `launch` (through `agents::launch`, which sends
  the session over the machine's connection), `check` (through `delivery_checks::launch`'s
  `there` and `execution::run_at`) and `settle`, with `worker_io::exchange`'s `away`. `run`,
  `dispatch` and `tick` no longer route while a machine exists. What `check` keeps of a failure
  is Python's `str(e)`: `py::json::error_message` words a JSONDecodeError as CPython's scanner
  does, and a failed start names the program as `Popen`'s OSError does. An answer with a value
  Rust cannot hold (NaN, an integer beyond 64 bits) fails with `routed_after_effect`, because the
  check has run by then. Twin tests compare `configure`, `check`, `job` and `settle` with Python
  against a stand-in `ssh`; the shadow cannot, since it would reach a real machine.
  `ticket_prepare` was ported in full after 1.40.64: `schedule` (in `tick`, through
  `guardrail_look.attempt`), `prepare` (in `run`, with `guardrail_look.export` and
  `signals.read_ticket`), `record` and the questions it asks. `guardrail_look` keeps its route.
  A report with a constant (`NaN`, `Infinity`) fails as Python's `parse_constant` makes it fail;
  one Rust cannot hold otherwise (another encoding, a lone surrogate, an integer beyond 64 bits)
  fails with `routed_after_effect`, since the agent has run by then. `ticket_prepare`'s test runs
  one scenario of 57 steps (thirteen tickets, each way a report can end, questions, a yes and a
  no) in two homes with stand-ins for the agent and the tracker, Python's engine in one and this
  port in the other, and compares every record after each step; its Rust side runs in a child
  process with the comparison clock and IDs.
  `ticket_voice` was ported in full after 1.40.64: `schedule` (in `tick`, after
  `ticket_prepare.schedule`): listening for an answer below the question, the comment that asks
  or says why nothing goes on, and the moves in GitHub (labels), Linear and Jira; `placed`, which
  a read of the tracker calls, now records a move whose reply was lost (`_arrived`), so
  `integrations.sync` no longer routes. Its test records every call of `schedule` and `placed`
  that tests/test_ticket_voice.py makes (660 on its 70 cases, engine-rs/shadow/record.py): the
  home as the call found it, the frozen clock, seeded IDs and each tracker request with its
  answer. A child process makes each call again in Rust and compares the result, the requests
  and every record and event after it (`twin::replay`).
  `second_look` (1.40.70) is ported in full: `look` in `run`'s verify step, `judge` for the look's
  own ticket, `schedule` in `tick`, and what `start.show`, `explain` and the brief say of it. A
  report Rust cannot hold exactly is unusable here (`invalid_report`): a constant or a number
  beyond 64 bits can never pass its checks in Python either, but Python would take a report in
  UTF-16 or one with a lone surrogate in a finding. Its test runs one scenario of ten steps (a
  change that is fine, one sent back and made again, two unusable reports, one nobody can tell, the
  look switched off, `start.show` and `explain`) in two homes with stand-in agents
  (`agents::fake`), and compares the tickets, the work's records and the order of every event
  after each step. It found that delivery's temporary folders drew seeded IDs, which Python's
  `tempfile` never does; they draw from the OS now. The same catch-up found that `signals.send`
  never kept a pull request's `number` (Python has since #68); it does now.
- `dispatch` resolves the home first, as `engine/controller.py` does with `Path(MW_HOME).resolve()`,
  so paths stored through a linked home name the real folder in both engines.

## What stays Python

Programs that run inside a client project's own Python environment, such as the protected test
drivers that `delivery_unittest.py` and `delivery_inline.py` provide to candidate containers, are
payloads for Python projects, as a JavaScript driver would be for a JavaScript project. They stay
Python and ship as files. Millwright's own decisions, state, scheduling and orchestration move to
Rust. When Millwright analyzes a client's Python source (Python `ast`), run the analysis as such a
payload with the project's `python3 -I`, returning JSON, unless a direct Rust equivalent gives
identical results.

## Proving a port

- Write request files in `engine-rs/shadow/<module>/*.jsonl` that build the state the module needs
  (through Python where the setup operations are not ported yet) and then exercise every operation
  of the module: success paths, each `require` failure, missing and wrongly typed arguments,
  replays with the same request ID, conflicting replays and stale revisions.
- Run `engine-rs/shadow/run.sh <module>`: it creates a fresh home, then compares Python and Rust
  request by request with a fixed clock and seeded IDs (Python through `shadow/python_entry.py`, Rust through the `shadow` feature of `mw-store`; shipped builds have neither). Every response and stored row must be
  identical, and every request the module owns must have been served by Rust.
- Then run the module's Python tests against the Rust path once the binary dispatches to Rust.

## For the step-6 changelog entry

`docs/changelog.json` is written by the release lane, so these notes wait here for the release
that removes the Python engine. That release's entry must tell auditors and operators:

- `millwright metrics page` and `millwright review` replace `scripts/evidence_page.py` and
  `scripts/reviewer.py`. The scripts stay as shims that run the binary through that release and one
  more published release, then go; the entry that removes them says so again.
- `metrics page` and `review` take options only in full. The scripts accepted abbreviations.
- `millwright quality-gate` replaces `scripts/quality_gate.py` on the same schedule; a failure
  prints one line instead of a Python traceback.
- HTTPS from the binary (`ci collect`, `gateway --remote`, job tokens) matches `http.client`, as
  the scripts did: it ignores `HTTPS_PROXY`/`NO_PROXY` and follows no redirect. It trusts
  OpenSSL's certificate files (`SSL_CERT_FILE`, `SSL_CERT_DIR`, else the system default files),
  not the macOS keychain.
- `ci collect` trusts only `SSL_CERT_FILE` when it is set; OpenSSL also read its default
  directory then. It refuses a GitHub page holding an integer past 64 bits, NaN, a lone surrogate or
  nesting deeper than 512, which the script read, and keeps a `Retry-After` past 2**63 as 2**63 - 1.
- `millwright enroll` and `millwright ci collect` exit 2 on a refusal or a usage error, as their
  scripts do; through the CLI they exited 1 before the port. A usage error of `enroll` prints
  the usage line with a message that names no argument.
- `millwright enroll --create-private`: a creation reply holding a value past 64 bits, NaN or a
  lone surrogate leaves the receipt pending (`github_creation_unknown_check_github`), so the next
  approval reconciles with GitHub; the script recorded the repository. GitHub sends no such reply.
- Where the two engines still differ in refusal order or error text, the Rust behaviour is the
  specification from that release on.

## Decisions recorded while porting
- **HTTPS client:** where Python uses `urllib`/`http.client` with the system trust store, Rust uses
  `ureq` with rustls and the platform's native certificates (`rustls-native-certs`), so no OpenSSL
  linking. Keep request construction (method, path, headers, body bytes, timeouts) identical to
  Python's. Python's trust store is OpenSSL's certificate files (`SSL_CERT_FILE`, else the
  build's default such as `/etc/ssl/cert.pem`; `SSL_CERT_DIR`, else `/etc/ssl/certs`), not the
  macOS keychain that `rustls-native-certs` reads there. `http.client`, which the operator
  scripts use, ignores the proxy environment and follows no redirect; `urllib` does both.
- **Regular expressions:** `pylib::re` (fancy-regex) reproduces Python patterns, including
  look-around. Prefer it over ad hoc matching.
- **Laptop helpers run by the CLI** move into the `millwright` binary, not into `mw-engine`.
  `engine/ops_tunnel.py` is ported to `src/tunnel.rs` (the service runs as the internal
  `millwright __preview-serve ALIAS`); the CLI no longer runs the Python file, which stays pinned
  in `ported.json` until the Python engine is removed. `tests/preview_tunnel.rs` replays its
  scenarios against both while the Python file exists.
- **Operator scripts** (`scripts/*.py`) move into the binary the same way, one script or one
  coupled pair per commit. `millwright ci baseline` and `ci observe` run `src/ci.rs` (from
  `scripts/ci_baseline.py` as of 1.40.56 and `scripts/ci_outcomes.py` as of 1.40.66); `MW_ENGINE=python` still
  runs the scripts, which `scripts/ci_collect.py` also imports. `src/argparse.rs` reproduces the argparse
  behaviour they rely on, help layout included (without Python's terminal colours).
  `tests/test_ci_engines.py` runs every case through both on twin homes, with a stand-in `gh`
  that logs each call. `millwright session` runs `src/session.rs` (from `scripts/session.py` and
  the `extract` of `scripts/agent_usage.py`) for the command lines whose parse it reproduces
  exactly; any other (help, abbreviations, usage errors) and a session file Rust cannot hold
  exactly go to the script before anything is sent, with a line in the fallback record.
  `tests/test_session_engines.py` takes both through one measured session on twin homes and
  compares output, exit, the controller's request IDs and fingerprints, and the effort records.
  `millwright gateway list`, `call` and `mcp` with `--socket` run `src/gateway.rs` (from
  `scripts/gateway.py`) and `src/mcp.rs` (from `examples/product/mcp_stdio.py`); `--remote`, the
  gateway host commands and the AWS helpers stay in the scripts for now.
  `tests/test_gateway_engines.py` answers both from one scripted stand-in gateway and compares
  output, exit and every request the gateway received. `--remote` (the private TLS client) runs
  the engine's `gateway_remote.exchange` port (`github_app::gateway_exchange`): TLS 1.3 with
  rustls and ring, the operator's client certificate, and the gateway's exact pinned certificate,
  its dates and its IP address. Where OpenSSL's server-purpose checks and rustls might judge a
  pinned certificate differently (key usage, a Netscape type, a CA flag, an extended key usage
  without serverAuth, another critical extension, a version 1 certificate, a key ring cannot
  verify), or the client key differently (encrypted, or a type ring cannot sign with), and for a
  job client (`kind: "github"`), the request goes to Python before anything is sent.
  `tests/test_gateway_remote_engines.py` runs both against a stand-in TLS gateway with
  certificates from a throwaway `openssl ca` (pinned, another certificate, another address, no
  address, expired, not yet valid, TLS 1.2 only, RSA, P-256 and P-384 keys) and compares output,
  exit, the request line and the client certificate the gateway saw. This adds no crate: rustls
  0.23.49 (Apache-2.0 OR ISC OR MIT) and ring 0.17.14 (Apache-2.0 AND ISC) were already in
  `Cargo.lock` through `mw-engine`. `millwright factory agent` and `factory
  mcp` run `src/operator.rs` (from `scripts/operator_agent.py`); `mcp --update-holds` and
  `--approve-hold` stay in the script until the update checks are ported.
  `tests/test_operator_engines.py` rebuilds each case at one path for both engines and compares
  output, exit and the files left behind. The new ports read JSON with `signed_zero`, as Python's
  float keeps `-0.0`. `millwright metrics page` runs `src/evidence.rs` (from
  `scripts/evidence_page.py`, its Python engine: the binary runs the script before the command's
  stage and when Python is chosen), a local signer for independent auditors
  with no Python and no fallback. It takes options only in full: the script's argparse also took
  abbreviations (`--proj`), which are now a usage error (exit 2). Usage errors print the same usage
  line with a message that names no argument. `tests/test_evidence_engines.py` compares it with
  the script, which is pinned like any ported source. `millwright review prompt|attest|history|score`
  runs `src/review.rs` (from `scripts/reviewer.py`, its Python engine, keeping its own
  top-level usage because `millwright review` with any other word is a controller operation). The
  packet check and `prompt` work on the exact JSON tree; `attest` refuses a packet or report serde
  cannot hold exactly (an integer past 64 bits, NaN, a lone surrogate) as `invalid_review_input`
  instead of Python's `invalid_code_review` or success, so no signature rests on a rounded value;
  `score` carries such values in a form that compares as Python's do and takes its digests from
  the exact document. `tests/test_review_engines.py` compares it with the original script. `millwright
  quality-gate ROOT` runs `src/quality.rs` (from `scripts/quality_gate.py`, its Python engine) over the
  engine's `quality_git`, `quality_packs` and `guidance_facts` ports and prints the same report;
  the script's tracebacks become one line. `tests/test_quality_gate_engines.py` compares both on
  small repositories for each outcome and on this checkout. `millwright ci collect` runs
  `src/ci/collect.rs` (from `scripts/ci_collect.py`, which `MW_ENGINE=python` still runs) over
  `pylib::http_client`, a port of the `http.client` GET it makes: the same request bytes, no proxy
  or redirect, a 15-second timeout per socket operation, Python's status-line, header (100 lines,
  `email.parser`'s folding) and body rules (Content-Length, chunked, or to the close; a short body
  is not an error), over rustls with `SSL_CERT_FILE`/`SSL_CERT_DIR` or the platform's store. The
  cursor, quota and signed outbox pages are Python's bytes. A GitHub page serde cannot hold exactly
  (an integer past 64 bits, NaN, a lone surrogate, nesting deeper than 512) is refused as
  `invalid_ci_metadata_or_transport` with the usual minute of backoff, where Python reads it;
  GitHub sends none. A `Retry-After` or `X-RateLimit-Reset` past 2**63 is kept as 2**63 - 1.
  `tests/checkout_ci_collect_engines.py` runs both against a stand-in GitHub API over TLS, with
  certificates from a throwaway CA (valid, another host name, expired, another CA), and compares
  output, exit, every request byte for byte, the cursor, quota, outbox pages and recorded
  measurements. Both read a pinned clock and connect to the stand-in in place of api.github.com
  while still checking api.github.com's certificate: the binary through `MW_DEBUG_CLOCK` and
  `MW_DEBUG_CONNECT`, which only debug builds read, so the test runs the debug binary: it builds
  one with `cargo build --locked` in the checkout, or fails saying how. A package has no
  target/debug, so the file is not named test_*: installed acceptance, which discovers test_*.py,
  never collects it, and CI runs it by name in the smoke list. `millwright enroll` runs
  `src/enroll.rs`, `src/enroll/github.rs` and `src/enroll/placement.rs` (from `scripts/enroll.py`,
  `enroll_github.py`, `enroll_placement.py` and the parts of `factory_common.py` and
  `factory_login.py` they use; `MW_ENGINE=python` still runs the script): the registered factory's
  configuration, sources from paths or GitHub (`gh api --include`, with its header and status
  rules), placement advice, the packet bundles, `--branch-rules`, `--create-private` with its
  receipt, and preview, approval and replay through `scripts/enroll_host.py`, which stays Python
  and runs on the host as before (`python3 -IB`, over `ssh` for a registered factory). Values are
  read as exact JSON. Before any effect (the creation receipt, the host's apply or recovery), a
  file, `gh` reply or host reply that serde cannot hold exactly (an integer past 64 bits, NaN, a
  lone surrogate, a reason that is not text) sends the command to the script, with a line in the
  fallback record. After one, the same reply is refused: a creation reply becomes
  `github_creation_unknown_check_github` with the receipt left pending, so the next approval
  reconciles with GitHub, where Python kept the repository; a host reply becomes
  `operator_input_or_transport_error`. Host replies to apply and recovery are printed as the host
  wrote them. `src/argparse.rs` gains choices, a `nargs="*"` positional and textwrap's hyphen
  breaks for this parser's help. Refusals and usage errors exit 2 under either engine, as the
  script does; through the CLI they exited 1 before. `tests/test_enroll_engines.py` rebuilds each
  state at one path for both engines, with a stand-in `gh` (a scripted GitHub), a `git` that maps
  GitHub URLs to local bare repositories, and an `ssh` that runs the host script here, and
  compares output, exit, every `gh`, `git` and `ssh` call with what `ssh` was sent, and the files
  left in the operator home, on help, usage errors, each refusal, registrations, local and `ssh`
  preview, approval, replay and check, GitHub sources and placement, branch rules, private
  creation, preserved assets, issue ownership (the terminal question included), reference
  recovery and the fallbacks. Differentials run the scripts on Python
  3.14 (`MW_PYTHON314` in CI): older versions differ in nesting limits and argparse text, which
  the ports follow only for 3.14. `tools/pin-sources.py` pins the scripts too, so a change on
  main flags the port.
- **Separate engine processes** (`engine/delivery_gateway.py`, started by `delivery.gateway`): the
  per-request decisions live in `mw-engine` (`delivery_gateway::serve`, one request in, status,
  headers and body out); the HTTP listener and process entry move into the `millwright` binary with
  `delivery.gateway`.
- **Reference interpreter:** Python 3.14. Record vectors and check standard-library behaviour
  against it (for example, `sum()` compensates ints after a float in 3.14, not in 3.12).
- **Following Python changes:** `ported.json` pins the SHA-256 of the Python file behind each port
  (`tools/pin-sources.py`), and `cargo test` fails when one changes. After merging main, port each
  listed change, prove it with the module's vectors and shadow fixtures, then re-pin that file.
- **Faults (1.40.65 `engine/faults.py`):** `ops/faults.rs` keeps the place a fault was made as the
  Rust file and line (`work.rs:812`), taken from `mw_store::Error::at` (`#[track_caller]` on
  `Error::new` and `Error::raised`); Python keeps the last engine frame of its traceback. A fault
  noted by one engine therefore names another place than the same fault noted by the other. Both
  name engine source only. `faults::aside` is `apart` where nothing reads the outcome.
- **Checks that ran (1.40.66 `engine/check_history.py`):** Rust ports what the readiness and
  guardrail reports read (`status`, `current`, `sources`). `guardrail.history`, which reads a
  project's GitHub run history over the network and saves a summary, is not among the Rust
  `guardrails` operations, so Python serves it. Its folder and refresh, and
  `recommended_level.save`, are used only by `guardrail_look`, which is routed.
- **Adding a repository (`millwright enroll --add`, 1.40.65):** `src/enroll.rs` ports `extend`.
  When the controller refuses the repository after the approval, the refusal prints the host's
  `stops`, `count` and `effect` read as exact JSON; a value serde cannot hold there (the approval
  has had its effect) becomes `operator_input_or_transport_error`. The host sends neither.
- **`millwright ci history`** (1.40.66, `scripts/ci_history.py`) still runs the script under both
  engines; it is a step-4 port of its own.
- **The `work` shadow on a tmpfs `TMPDIR`:** economy's storage limit wants 4 GiB free under the
  home. Where `TMPDIR` is a smaller tmpfs (as on t3os-1's `/dev/shm`), the `work` shadow fails
  on that limit under both engines. That is the machine, not a difference between the engines:
  with `TMPDIR` on disk under `/tmp` it passes (claims 14/14, slots 23/23). The `claims` fixture
  also moves a folder out of `/tmp`, so `TMPDIR` must be on the same filesystem as `/tmp`.
- **A project's `gaps` as a list (1.40.65 `project_extend.unread`):** `gaps` maps each
  repository that could not be read to why, as `project.adopt` and `project.extend` have always
  written it. `unread` fails with `AttributeError` on a list, which no stored project holds, and
  Rust does the same. The readiness vectors keep that malformed case and add the real shapes: a
  repository that could not be read, and one that joined later (`needs_a_newer_version`).
- **A ticket without a role (1.40.65 `ticket_investigation.current`):** `current` now asks
  `ticket_start.steady` for a ticket with an episode, which reads `t["role"]`. `work.submit` always
  sets a role, so only malformed tickets fail there (`KeyError`, in both engines). The vectors
  keep those cases and add the same tickets with a role.
- **Why an update is held (1.40.67, #432, `ops.platform_action`):** the installer may take 360
  seconds, a cut-off installer says `installer_cut_off`, and a held install gives the installer's
  own `held` cause, detail and next step, else `unexpected`. Two answers Rust cannot give exactly,
  because the install has already run and cannot go to Python: installer output that Rust cannot
  hold exactly (a number past its range) reads as `unexpected`, and a `next` that is not text
  (which release.py never writes) is given as its JSON text.
