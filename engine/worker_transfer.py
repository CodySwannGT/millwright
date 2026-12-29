"""Compose optional forecasts with the accepted worker transfer in its transaction."""
import agents
from operations import WORKER_TRANSFER as OPS


def handle(c, op, a):
    # Claims, budgets, worker identity, the fence and returned tree belong to
    # the worker protocol. Only enrich the receipt once it accepts the request.
    request = a
    if op == "worker.return" and "prediction" in a:
        request = {key: value for key, value in a.items() if key != "prediction"}
    if op in ("worker.checkout", "worker.chunk"):
        import worker_chunks

        if op == "worker.chunk":
            return worker_chunks.read(c, request)
        result = worker_chunks.checkout(c, request)
    else:
        if op == "worker.return" and c.role == "worker":
            attempt = c.get("attempt", a.get("attempt"))
            if attempt and attempt.get("manifest"):
                import worker_chunks

                worker_chunks.current(c, dict(a, manifest=attempt["manifest"]))
        result = agents.handle(c, op, request)
    if op in ("worker.pull", "worker.checkout"):
        import check_placement

        lease = c.need("attempt", result["attempt"])
        ticket = c.need("ticket", lease["ticket"])
        project = c.need("project", ticket["project"])
        checks = check_placement.advertised(c, project, ticket)
        return dict(result, context=dict(result["context"], predictable_checks=checks))
    if op == "worker.return" and "prediction" in a:
        import check_placement

        candidate = c.need("candidate", result["candidate"])
        return dict(result, prediction=check_placement.returned(c, candidate, a["prediction"]))
    return result
