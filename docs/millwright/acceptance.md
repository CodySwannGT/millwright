# Comparing acceptance work

Run `python3 -IB scripts/compare_acceptance.py baseline candidate` on two retained evidence directories from `scripts/accept.py`. Each directory needs its own successful `run.json` and matching `trace.jsonl`. Use trusted local records. The script checks the recorded trace digest, host OS, architecture and suite mode. It prints aggregate numbers and revision identifiers. Keep raw traces private.

## Which numbers answer which question?

* Use full elapsed seconds and child CPU seconds for the cost of the entire installed run. Child CPU excludes work done on other hosts or in a separate container runtime.
* Compare median and p95 latency for the matched calls. A case matches only when both traces have the same recorded test name, operations, success flags, reason codes and multiplicities. The comparison tolerates callback reordering. An extra retry, missing denial or new operation excludes the whole case. With no matches the timing fields are null.
* The difference in summed call time is candidate minus baseline. Concurrent calls can overlap. This sum measures aggregate waiting across callers and can exceed elapsed time.
* Look at unmatched calls and changed, added or removed cases before interpreting a speedup. Some tests use no traced calls. Check both test logs, selected case IDs, omissions and independent verdicts. Matching call shapes cannot establish identical payloads or equivalent results.

The comparison is observational. For a causal trial, run both artifacts on the same inputs, alternate order, include preparation costs, and compare returned values and persistent effects. Check whether faster local work changes time to healthy deployment, interventions and later corrections before adopting a policy.

## Adding a controller operation

Register the operation and its owning module in `engine/operations.py`. Keep the catalog independent of handler imports. Implement authorization and behavior in the owner. The controller imports the selected owner only after the ordinary request checks. `core.registry()` still loads the complete registry for explicit runtime verification. Run `PYTHONPATH=tests python3 -B -m unittest -v test_dispatch test_accept_build` and the check for the operation itself.
