# Checking that a test detects a defect

For Python services, register a protected command and the behavior it must detect. For example, a project with an `app` component can specify the following policy.

```json
{
  "checks": [{
    "id": "tariff",
    "cwd": "app",
    "argv": ["python3", "-m", "unittest"],
    "cases": ["test_charge.Review.test_total"]
  }]
}
```

Run `check.run` on the committed candidate. Inspect `tests[].controls`, `passed_cases`, `missing` and `log_ref` in `check.show`. A successful RPC can carry an inconclusive or failed verdict. An inconclusive required case prevents ordinary landing and promotion. With `fresh:true` the controller re-executes the check.

## What counts

The controller supplies a Python driver to a networkless container. The original discovery run uses ordinary unittest results. Failures stop verification. Skips, absent cases, duplicate identities and incomplete results cannot supply passing evidence. A clean original run triggers a fault trial in the same container. The controller forks before application imports and extracts the same immutable archive afresh for the trial. There is one container launch per command. The arms share the container's scratch space outside their source directories.

During each test method the trial perturbs values returned by local application functions. This includes scalar values and immediate scalar members of mappings, lists and tuples. Test modules matching unittest discovery and conventional test directories are excluded. Fixture setup and teardown do not earn detections. The unchanged test must now reject a result after a perturbation. Helpers, ordinary comparisons and explicit exceptions work. The observer records the first touched boundary, hit count and observed exception type. No test syntax is prescribed.

| Control outcome | Meaning |
| --- | --- |
| `detected` | The originally successful case rejected a fault during the test body. |
| `runtime_error` | The trial crashed incidentally. Inspect `error` for the exception class. This case earns no credit. |
| `survived` | The changed output failed to trigger a rejection. Check that the test actually examines the result. |
| `not_exercised` | The driver saw no supported value change in this test. Check the behavior and adapter. |

Only detected cases count toward required names or the minimum. A successful additional case without a detectable control earns no credit and may remain advisory. Register full case IDs to distinguish methods with the same name. The managed appointments product narrows the slot and checkout trials to their actual API functions. The first offsets the returned slot by one. The second increases the returned amount by two cents. Changing a test to exercise an unrelated behavior cannot satisfy those bindings.

By default, the managed product checks starting prices and inventory before a journey. An altered starting price fails [environment readiness](delivery.md#verify-the-starting-state). With the correct starting prices, the service could still overcharge at checkout. A protected HTTP consumer checks the actual packaged service during verification and staging. It uses two new identities and orders of two and three items with reversed retries. This checks the example's published synthetic price schedule even if an edit changes both the calculation and the tests. The consumer runs in a separate container with no candidate files.

Assertions and explicit exceptions raised by local tests or helpers count as rejections, including inside subtests. The driver inspects the failing instruction in the originating traceback frame. A helper can deliberately raise `TypeError` for a mismatch. An implicit `TypeError` from arithmetic or a missing dictionary entry does not establish a rejection.

## Checking side effects

For an operation that returns `None`, register a protected inline probe that observes the effect directly. This example checks a receipt in the disposable filesystem. The wrong amount fails the assertion. A passing process must also report the expected case.

```json
{"id":"receipt","cwd":"app","cases":["amount recorded"],"argv":["python3","-c","import receipt, pathlib; p = pathlib.Path('output'); receipt.write(p, 203); assert p.is_file() and p.read_text() == '203'; print('amount recorded')"]}
```

## Limits

A mutation sample demonstrates sensitivity to the exercised fault. A test might fail for an incidental reason, particularly with flaky tests or shared state. The generic trial does not cover every domain or side effect. For example, a process invoked through a shell, native extensions and exception-only APIs may expose no Python return to perturb. Bind those cases to an independent protected verifier at the appropriate interface. Keep its challenge inputs and signing authority away from implementers. In-process Python results cannot establish integrity against hostile introspection or deliberate instrumentation tampering.

Registered Python inline probes can exercise imports, assertions and named conditions. After a successful assertion or named result that loaded local Python, the controller repeats the command on a fresh extraction with the same return perturbations as unittest. When a return changes, an assertion in the registered program must reject it or the corresponding named condition must fail. A discarded error list, an unrelated runtime error or a surviving checker earns no behavioral credit for that trial. A command assertion does not prove each named case. See the replay hit count in the check log.

An import-only probe checks loading. File assertions and side effects with no supported return to change remain ordinary contract checks. Inline results stay separate from per-case unittest mutation counts. A broad but legitimate range check may survive a small perturbation. Add an independent boundary example when that happens. No single trial establishes correctness.

Run the controls through the public interface with `PYTHONPATH=tests python3 -B -m unittest -v test_effectiveness`. The suite includes a seeded pricing regression, hollow cases, swapped behaviors, a coordinated change of implementation and fixture expectations, helper checks, optional cases and inline wrappers.
