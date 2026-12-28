"""Interpret provider job clocks without reading a name or step into a report."""


def unassigned(job):
    # GitHub can give a cancelled job a synthetic start at creation, even if
    # the queue never assigned it. Missing fields are not affirmative evidence.
    return (
        job.get("status") == "completed"
        and job.get("conclusion") == "cancelled"
        and all(type(job.get(k)) is int and job[k] == 0 for k in ("runner_id", "runner_group_id"))
        and job.get("runner_name") == job.get("runner_group_name") == ""
        and job.get("steps") == []
        and isinstance(job.get("created_at"), str)
        and job["created_at"] == job.get("started_at")
    )


def carried(attempt, created, start, end):
    # A partial rerun can copy a prior execution under a fresh job ID.
    return (
        type(attempt) is int and attempt > 1
        and None not in (created, start, end) and start <= end < created
    )
