# Independent checkout replay

A comparison becomes portable at a specific revision. Its private file includes application source, the workload generator, pinned image, isolation flags, seed, SQL and payment observations, timing distributions, run order, expected signature and recorded verdict. Apply the project's source access and retention policy to the entire file. Only a trusted operator may export or replay it.

1. On the originating installation, identify a completed comparison with `millwright list --kind comparison`. Run `millwright diagnostic export --bundle ID --output /private/path/checkout.json` outside the installation home. Existing files are never overwritten.
2. Transfer the file inside the same approved trust boundary and authenticate the returned SHA-256 over an independent trusted channel. Recomputing a digest solely from an untrusted download does not establish origin.
3. On another clean installation with the same release and cached Docker image, run `millwright diagnostic replay --file /private/path/checkout.json --sha256 DIGEST`. No project, database snapshot, authority, original workspace or network download is required. The runtime validates the detached digest, all referenced objects and its own verifier and generator versions. It reruns all six arms on clean stores. Imported claims cannot authorize a release. Independent results live under `list --kind independent_replay`.
4. On the original controller run `millwright diagnostic followup --bundle ID` for the exact comparison referenced by the release manifest. Changing the recipe requires a new comparison on all arms. Preserve earlier records. Unresolved evidence and missing objects cannot satisfy the delivery gate.

## What constitutes a successful checkout

The verifier reads the inventory and payment databases after the buyers finish. For each test cart, the order ID, cart, price, final paid callback and retry log must agree. It also checks the full stock table. In the last-unit race either buyer may win. Only the winner may reserve the unit, create the order or receive a charge and confirmation. The losing buyer must see that the item sold out. A correct return value and a single charge alone cannot establish this.

Changing the probe or its scoring rules invalidates prior verification for promotion. Reproduce the comparison with the updated installation. Historical records retain the evidence their verifier collected.

## After promotion to a cohort

For a release with checkout comparisons, include a `checkout` object with a normal `release.observe` sample. Register a trusted observer according to [delivery policy](delivery.md). Send the release ID, cohort exposure percentage and observation time in Unix seconds. The remaining fields describe eligible carts of at least the incident size, their total stock queries, completed and declined orders, failed reservations and the baseline p95 in the same units as the observation.

```json
{"release":"RELEASE_ID","cohort":5,"at":0,"eligible":120,"queries":120,"completed":119,"declines":1,"reservation_errors":0,"baseline_p95":150,"minimum_size":40}
```

Replace the placeholder time and ID with measured values. The sample must be at most five minutes old and must follow creation of this release. Fewer than 100 eligible orders or missing attribution leaves confirmation pending. A reduction in queries alone cannot establish a latency improvement. Regression produces a separate follow-up record and invokes rollback. Trusted sample origin, production representativeness and later business impact require their own evidence. A local replay makes no customer purchase.
