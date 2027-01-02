# Choosing the engine

Millwright is moving from a Python engine to a Rust one (#234). The `millwright` binary serves each
request with Rust where this release has Rust for it, and hands the rest to Python before any
effect. Both give the same answers and store the same bytes. You can send everything to Python on
a factory at any time, with no update or rollback:

```sh
millwright engine --set python
```

Run it on the factory's own machine, as the user that runs the factory (with the same `MW_HOME` if
the service sets one). It writes `HOME.engine.json` beside the home, for example
`~/.millwright.engine.json` for `~/.millwright`, readable by that user only. Every entry point reads
it each time it runs: the controller service at each request, so no restart is needed, and also
`embed`, `--host ALIAS preview`, `metrics page`, `review`, `quality-gate`, `ci`, `enroll`,
`session`, `gateway` and `factory agent`. The commands that replaced a script run that script,
which gives the same output under the same command name.

`millwright engine` alone shows the current choice without changing it. To return to the default:

```sh
millwright engine --set rust
```

The reply is JSON. `result.engine` is the engine that serves the controller's requests, and
`result.why` says why: `default`, `setting`, `environment` (`MW_ENGINE=python` in that process's
environment), `setting_unreadable`, or `stage`. `result.setting` is what the file says, and
`result.before` what it said before a `--set`. `result.stage` and `result.entries` name what this
release can run in Rust at all: releases of the landing series switch on one group at a time
(engine-rs/LANDING.md). In the first of them nothing runs in Rust, and the setting changes nothing.

A setting file that others can write, that is not a regular file, or that holds anything but
`{"engine": "python"}` or `{"engine": "rust"}`, is read as Python, and `result.setting` is
`unreadable`. Fix it with `--set`. The file is outside the home, so backups, restores and
retirement leave it alone: set it again on a restored factory if you need it there.

`MW_ENGINE=python` in a process's environment chooses Python for that process only.

## What Python served

Each request Rust hands to Python adds one line to `HOME.engine-fallbacks.jsonl` beside the home:
the time, the release, the operation and a reason code, never arguments or stored values. Requests
of restricted workers and tokens are not recorded, and nothing is recorded while Python is chosen.
Reasons include `staged` (this release does not serve that operation in Rust yet), `held` (it
reached such an operation partway, before any effect), `unported`, `inexact` (a value Rust cannot
hold exactly), `pending` and `routed_MODULE`. A request that would have to go to Python after it
already changed something fails instead, with `fallback_after_effect` or `routed_after_effect`, so
nothing is done twice.
