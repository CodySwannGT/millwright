# Adding a worker to one controller

Keep one active controller for the project. It owns tickets, leases, reservations,
mirrors, verification and delivery. Run a separately enrolled worker on each
trusted host. A second controller restored from a backup is a recovery
procedure and cannot coordinate a pool.

## Resumable input

Use the [enrollment procedure](ops.md) with a matching client and controller.
Recheck commissioning after changes to software or host identity. Restrict
each worker to the required project and role. Only offline work is supported.
The default inline protocol is unchanged. It requires a file map strictly
below 12 MiB after JSON and base64 encoding. For fresh pulls the controller
now measures that map from pinned Git entries before creating a worktree.

For a project permitting larger transfers, set the integer
`policy.worker_transfer_mib` to a value from 1 through 96 and include the worker
in `policy.workers`. Leave the limit absent to disable resumable checkout.
Request the limit separately on the worker. For example, after configuring a
limit of 64 MiB, use a new private workspace under a trusted parent.

```sh
python3 scripts/worker.py pull --host PRIVATE --instance "$UUID" --credential "$CRED" \
  --workspace "$JOB" --ticket "$TICKET" --expected "$REV" --chunked-mib 64
```

The controller applies the smallest of the worker and project limits, the
ordinary project source limit and the reservation. It also checks storage
including the manifest and checkout. Existing exclusions and private-file
checks apply. A manifest may cover at most 20,000 files and occupy at most
4 MiB. A changed source, restored draft or Git conversion can still fail
after preparation. Inspect failed attempts and workspaces before recovery.
Only the controller can reassign work.

If interrupted, retry only with the same destination, credential and controller.

```sh
python3 scripts/worker.py retry --host PRIVATE --instance "$UUID" --credential "$CRED" --workspace "$JOB"
```

The client saves one request ID and checks every staged 2 MiB part before
reusing it. The controller authenticates each read against the current worker,
attempt, fence, manifest and budget. It stores the manifest and checkout
receipt. Part contents are omitted from request history. Allow temporary disk
for the parts, assembly and Git objects. The client checks free space before
assembly. A failed attempt may leave private staging files on the worker.

Wait for a successful pull or retry before passing only `$JOB/source` to the
editor. Keep credentials, local Git metadata, staging and the lease private.
A retry resumes checkout only, including after an interrupted `run`. If a
chunked pull finished but its reply was lost, the same command can confirm
an unchanged workspace under a current lease. The client checks the saved
copy, asks the controller to confirm the transfer and verifies the private
Git index and object contents before reporting success. It never reapplies a patch.
Pass the original `--ticket` and `--expected` to check them as well. Keep any
edits if inspection fails. Inspect the workspace before applying an edit. A lost return reply can be reconciled
by returning the identical result under the same lease. The existing patch
limit, independent verification and owner continuation still apply. Stop on
a hold, expired lease, revocation or changed assignment. Keep any unreturned
edits private for review. Drain transfers before downgrading either endpoint.

## Capacity preview

The owner can compare a busy worker with a commissioned spare for a fresh,
authorized offline ticket. With a current ticket revision, run the following
command on the controller.

```sh
millwright worker.capacity '{"ticket":"job","expected":1,"primary":"builder1","spare":"builder2","mib":64}'
```

The controller checks ordinary admission, the project limits, current worker
qualifications, overlapping work, verifier use and storage pressure. It simulates
the reservation inside a rolled-back savepoint. If the spare could take the
work and the primary is busy, save the returned `sample`. Supply it as
`prior` on the same request 60 to 299 seconds later. A change in the ticket,
workers, active assignments or relevant policy can invalidate the sample.

To assess a trial, also supply `study` with the matching `scope`, the study
completion time `at` in Unix seconds and a `pairs` list. One observation
in the list looks like this.

```json
{
  "case": "batch-1", "first": "one", "jobs": 2, "budget_micros": 130,
  "guards": true, "regression": false,
  "one": {"accepted": 2, "cost_micros": 120, "first_ms": 50, "elapsed_ms": 200},
  "two": {"accepted": 2, "cost_micros": 120, "first_ms": 50, "elapsed_ms": 150}
}
```

Compare one and two workers on at least four distinct held-out batches
representative of the same work and hardware. Randomize the first run and
repeat each batch in reverse order under one common budget. Require all jobs
to pass independent checks. Include setup, queuing, retries and verification in
elapsed times and all costs in millionths of the same currency. Record time
to first verified result separately. Set guards true only with complete safety,
cleanup and fault detection evidence. Delayed defects count as regressions.

The preview declines if the study is a day old, first results slow down,
total cost per accepted result rises, guards fail, a regression occurs or
the mean relative reduction in completion time minus two standard errors
falls below 5%. It averages both orders within each batch before estimating
variation. It also requires at least a 5% reduction in total elapsed time
per accepted result across the full comparison. Fast small jobs can otherwise
hide a slowdown in a large job. This is a screening rule for operator-supplied evidence. It cannot
attest to the supplied measurements or establish production performance.

The strongest response is `review_one_worker_trial`. Every response has
`preview=true` and `authority=false`. No machine is started, work assigned
or spend authorized. An eventual trial should require an explicit host grant,
a hard cost and time limit and a fresh admission check. Stop new assignments
on drift, fault, cost regression or an empty queue. Drain existing leases
before removing capacity and verify the final observed cost.
