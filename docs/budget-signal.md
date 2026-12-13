# Budget at dispatch

Read the top-level `budget` in the assignment delivered on standard input. Enrolled workers receive the same object in `context.json`. The controller computes it from the actual reservation when dispatching the work. The original `work.budget` stays intact for comparison.

| Field | Meaning |
| --- | --- |
| `requested` | Original ticket budget, including any user-specified fields. |
| `limits` | Reservation ceilings after applying factory, project, parent, ticket and profile constraints. These include seconds, compute seconds, storage bytes, quota, experiments and the authorized cash cap. |
| `started_at` | When this attempt reserved its resources, in Unix seconds. |
| `as_of` | Controller time in Unix seconds when it prepared the launch or handoff. |
| `expires` | Absolute controller deadline in Unix seconds, including a shorter profile lifetime if applicable. |
| `remaining_seconds` | Exact difference between `expires` and `as_of` at the sample. |
| `profile_expires` | Profile authorization expiry or null for a profile without one. |
| `attempt`, `policy` | Attempt ID and effective cost policy mode. |

Use `expires` to account for transfer, startup and elapsed time. A retry or later phase does not reset the lease. The reservation covers the attempt, including subsequent verification. For elapsed time on a clock-synchronized worker, compute `max(0, expires - current_unix_seconds)`. Allow for clock skew. The controller retains authority over acceptance. The remaining-time field is a timestamped measurement. No countdown or token balance is inferred from it.

An offline transformation, external process, advisory consultation or official client receives this assignment through the same launch path. The controller checks the lease before spawn, accounts for process startup in the timeout, and rejects expired results. A remote worker receives the handoff time and deadline before checkout. When it returns a patch, the controller measures the remaining time again before applying it. Inspect the attempt's `transfer_budget` and `launch_budget` with `millwright record --kind attempt --id ATTEMPT`. A pre-claim context has no active reservation.

Run `PYTHONPATH=tests python3 -B -m unittest -v test_budget_signal` with the approved Python image available locally. The suite captures stdin inside an isolated external process, delays a previously claimed attempt, checks advisor output, tests the timeout with a sleeping process, and compares a transferred job's saved context with the controller's receipt.
