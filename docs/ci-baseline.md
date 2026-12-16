# Measure GitHub Actions before changing runners

Use this optional read-only report for one authorized GitHub.com repository. It needs GitHub CLI (`gh`) with existing Actions read access. No AWS account, factory or runner is required. Run it outside CI if an extra workflow run would distort the sample.

```sh
millwright ci baseline OWNER/REPO --limit 10
```

The default is 10 completed runs and the range is 1–30. The command requests one [workflow runs page](https://docs.github.com/en/rest/actions/workflow-runs#list-workflow-runs-for-a-repository) and up to one [jobs page per attempt](https://docs.github.com/en/rest/actions/workflow-jobs#list-jobs-for-a-workflow-run-attempt). It uses the attempt number observed on each run, with up to 100 jobs per run. Earlier attempts are outside this sample. All requests use GET. The command never downloads logs, triggers reruns, edits workflows or installs a runner.

## Read the JSON

Start with `result.runs`, `jobs` and the coverage counts. A successful command can return an incomplete sample.

* `runs_omitted` counts runs outside the window according to GitHub's total. `jobs_omitted_on_readable_pages` counts jobs beyond the first page. Unreadable attempts have unknown job counts and appear under `runs_unreadable`. Empty pages are recorded separately in `runs_without_jobs`.
* `queue_seconds` is job creation to start. It can include scheduling delays beyond runner capacity. `duration_seconds` is start to completion. Each reports observed and missing samples plus nearest-rank p50 and p95. The rank is the percentile times the sample size, rounded up. Zero is a measurement. Missing, invalid and reversed timestamps are excluded from the affected metric. No observations yields `null`.
* `total_job_minutes` sums observed durations before rounding to three decimals. Concurrent jobs each contribute their full time. This measures job runtime. It does not estimate wall time, charges or savings.
* `run_failures` and `failures` count literal failure conclusions on runs and jobs respectively. Timeouts, cancellations and skipped jobs have separate counts. Skipped and unfinished jobs are excluded from both timing metrics. A timed-out or cancelled job can still have measured runtime.
* `by_label` groups jobs by each distinct requested runner label. A job can belong to multiple groups, so use overall totals instead of adding groups. Missing labels appear under `null`. Treat labels as untrusted JSON data. Avoid passing them to shells. Keep reports private because repository and label names may identify internal systems.

For a before-and-after comparison use comparable workloads and sample sizes. Check failure counts and missing coverage alongside timing. A few long jobs can dominate p95 in a small window. The report alone cannot establish whether changing hosts caused a difference.
