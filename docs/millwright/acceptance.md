# Comparing acceptance work

Run `python3 -IB scripts/compare_acceptance.py baseline candidate` on two retained evidence directories from `scripts/accept.py`. Each directory needs its own successful `run.json` and matching `trace.jsonl`. Use trusted local records. The script checks the recorded trace digest, host OS, architecture and suite mode. It prints aggregate numbers and revision identifiers. Keep raw traces private.

## Which numbers answer which question?

* Use full elapsed seconds and child CPU seconds for the cost of the entire installed run. Child CPU excludes work done on other hosts or in a separate container runtime.
* Compare median and p95 latency for the matched calls. A case matches only when both traces have the same recorded test name, operations, success flags, reason codes and multiplicities. The comparison tolerates callback reordering. An extra retry, missing denial or new operation excludes the whole case. With no matches the timing fields are null.
* The difference in summed call time is candidate minus baseline. Concurrent calls can overlap. This sum measures aggregate waiting across callers and can exceed elapsed time.
* Look at unmatched calls and changed, added or removed cases before interpreting a speedup. Some tests use no traced calls. Check both test logs, selected case IDs, omissions and independent verdicts. Matching call shapes cannot establish identical payloads or equivalent results.

The comparison is observational. For a causal trial, run both artifacts on the same inputs, alternate order, include preparation costs, and compare returned values and persistent effects. Check whether faster local work changes time to healthy deployment, interventions and later corrections before adopting a policy.

## Timing-sensitive executor checks

The shared guidance comparison launches 32 containers across two evaluations. One baseline call timed out during a parallel installed run. Nearby host load samples were below the admission ceiling. Other runs passed with the same modules active. Overlap is a risk we can remove, but the timeout alone does not establish its cause.

Set `requires_exclusive_executor = True` on a test class when competing modules could change what its timed comparison measures. In sharded acceptance, selecting a case on that class puts its entire selected module before the parallel pool. These modules run one at a time with the usual child process, deadlines and failure checks. This orders children of one runner only. Other processes can still use the executor.

Run `PYTHONPATH=tests python3 -B -m unittest -v test_accept_build.ParallelCases`. In an installed run, compare the module times recorded by `scripts/accept_suite.py --execution`. Each exclusive module must finish by the next module's start. Compare all case names, verdicts and full elapsed time. The pool queue starts after the exclusive phase, so queue and load waits alone miss its cost.

## Adding a controller operation

Register the operation and its owning module in `engine/operations.py`. Keep the catalog independent of handler imports. Implement authorization and behavior in the owner. The controller imports the selected owner only after the ordinary request checks. `core.registry()` still loads the complete registry for explicit runtime verification. Run `PYTHONPATH=tests python3 -B -m unittest -v test_dispatch test_accept_build` and the check for the operation itself.

## Measuring verification overhead

When verification gets slower, separate the work under test from the cost of collecting its evidence. Count subprocesses by operation on disposable installations. Recheck the result without instrumentation. Child CPU omits the Docker daemon and parts of a container workload. Include elapsed time and count changes to persistent state as well.

Release reconciliation needs the identity of a path at every edit when tickets overlap. A local trial with four revisions, 126 paths at two depths, a reversion and a subsequent edit took 504 Git reads before batching and eight after. The remaining contribution was the last edit in both orders. With a single path both implementations needed four reads. The savings depend on how many edits overlap at the same pins.

Run `PYTHONPATH=tests python3 -B -m unittest -v test_verification_work` to check the worktree, batch boundaries, literal paths, missing trees and container removal. The tests count Git calls and check actual values without a machine-specific time limit. For broader integration, run `test_combination` and `test_delivery.Delivery.test_combined_records` with Docker on an installed package. Keep preflight checks fresh across requests, check stopped containers by exact name and retain the independent check after removal.

## Continuity across hosted changes and restore

Run `PYTHONPATH=tests python3 -B -m unittest -v test_github_app test_factory_github test_github_actions test_upstream_review test_delivery_baseline test_preserved_assets test_enroll_recovery` with the normal local verification image and age tools installed. The upstream case runs registered commands against two local Git repositories. Its GitHub transport uses a deterministic protocol fixture. It drops the merge reply, verifies a single write and refuses to mark a different deployment as complete.

The restore cases exercise a relocated encrypted backup, an unchanged path, an edited project page and an unrelated remote. The large-source case exceeds the default byte limit using repeated Git objects. Compare object IDs, the sparse index, publication and the actual check artifact. A smaller artifact on its own cannot prove that the original history survived.

## Recovery across age versions

Run `PYTHONPATH=tests python3 -B -m unittest -v test_factory_recovery test_recovery_change test_factory_access test_gateway_service` with the matching CLI. Repeat with age 1.3 and 1.4. A default key on just one version can hide an incompatibility. Verify a round trip with each supported native format, rejection of multi-key and mismatched identities, the original recipient on reconfiguration, and refusal before installation on a writer without the required format. Keep the deployment bootstrap and the separate operational recovery schedule distinct.

## Failed writes under storage pressure

Run `PYTHONPATH=tests python3 -B -m unittest -v test_health_observation`. A failed artifact, heartbeat or exclusive write must release its own staging file while preserving the previous destination and unrelated files. Check the directory contents before retrying. A later successful read can hide the abandoned allocation.

For a physical capacity check, give a disposable Linux guest its own small filesystem. Start a scheduled job and retain a referenced proof. Leave less room than the next proof or archive requires and inspect the failed write before releasing any space. At zero free space, verify emergency health, an unchanged external heartbeat and a held tick. Free only the disposable filler, inspect the original request, and check the audit chain, proof bytes and single terminal event after recovery. A killed process may never reach cleanup. Never remove files solely by a temporary name pattern.

## Confirming the installed test selection ran

The installed runner records test identities before execution and checks each against the actual unittest results. A missing case, duplicate, empty selection or expected failure cannot satisfy the selection. Successful runs write the passed and skipped identities to `cases.json`. The `run.json` receipt includes their counts, the completion flag and SHA-256 digests for both that list and the verbose test log. A local run with missing optional tools reports partial coverage. A prepared release cannot pass with skips.

Run `PYTHONPATH=tests python3 -B -m unittest -v test_accept_build.InstalledCases` to exercise omitted and repeated cases, including a suite that reports the right count while omitting a failing case. This checks delivery of the selected tests. Independently compare the selection with the reviewed requirements and the previous release. Removing a test before discovery or weakening its assertions needs that separate review.

For parallel runs, the parent also checks how each worker exited. A worker can finish writing a passing report and still fail while closing it or shutting down. The parent must fail the run and withhold `cases.json`. Run `PYTHONPATH=tests python3 -B -m unittest -v test_accept_build.ParallelCases` to check a late exit, a crash before reporting and an ordinary test failure.
