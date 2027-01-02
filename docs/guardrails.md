# What does this project have covered?

Ask whether each need is met, how anyone knows, and what to do about the gaps that matter. Millwright does not care which tool, vendor, person or agent meets a need. It never adds or enforces one because of this report.

After [adoption or refresh](quality.md), read the report for a project you own.

```sh
millwright quality guardrails --project portal
millwright mission status --project portal --guardrails
```

The first command returns a project report. The second adds that same report to readiness. In a project-scoped MCP session call `quality_guardrails` without arguments. The report is advisory. `areas` holds the answers and `next` holds the work, most useful first. Reading it does not execute project checks, send requests to providers, open tickets, change enforcement or authorize spending.

## Look, report, offer

There are ten fixed areas: behavior, code, review, secrets, security, load, access, shipping, running and context. Each starts with a few questions about what kind of mistake would get through. "Do the pieces work together?" is a question. Integration tests are one possible answer. The `examples` are there to help an agent new to the subject. They are not requirements.

**Look.** An agent reads the project and answers. Nobody fills in a form. Write everything it needs to a new folder, let it work there, then record its report:

```sh
millwright guardrail.look '{"project":"portal","output":"/ABSOLUTE/NEW/FOLDER"}'
millwright guardrail.record '{"project":"portal","report":"/ABSOLUTE/NEW/FOLDER/report.json"}'
```

The folder has instructions, the questions that need a look, what is already known, what people said and the current source without private files. Add `"all":true` to examine everything again. The report names the look it belongs to. A report from an earlier look is refused, because its answers and line numbers are about older source.

Each answer is checked and recorded on its own. `recorded` lists the ones that held up. `refused` says what is wrong with each of the others. Correct those and send the file again. Answers already recorded are left alone. When the project moves on during the look, a cited line is found again if it is unchanged. An answer that somebody changed meanwhile is refused, and the next look shows the agent what changed. A report counts as an agent's work whatever it says about itself. It cannot say what a person said, record options or a choice, or approve anything.

**Let it look by itself.** Nothing starts on its own until the owner approves it for a project. The approval names one agent profile, how many times it may look, how many seconds each look may take and when the approval ends:

```sh
millwright guardrail.watch '{"project":"portal","profile":"reader","revision":1,"limit":10,"seconds":1800,"until":UNIX_TIME}'
millwright guardrail.watch '{"project":"portal","stop":true}'
```

The profile must have the `foreman` role, may work on this project and must not be billed per use. An unpaused autonomous factory then looks when a project is new or its source changed, at most once a day. A person who corrects an answer does not wait for the next day. The agent works in its own container with only the folder. It has no history, no private files and no results from elsewhere, so it says `unknown` more often than an agent you start yourself. A question that got no answer it could record gets one more look the next day. After that, a question is not asked again until the source or something else about it changes.

To change the approval, send it again with `expected` set to the current revision. That starts the count again. A changed profile, a changed approval or `stop` ends a waiting look, and a report from a look that was still running is not used. A pause holds a waiting look until the factory resumes. A failed look counts against the limit and is tried again after a day. When the agent has used up its subscription limit, a look that began waits and goes on by itself, and no new one starts until the agent is back. That does not count as a failed look. When you start a look by hand, a waiting one makes room for it and does not count. While one is running, `guardrail.look` says so.

`examination` in the report says how many questions wait for a look, when an agent last reported, whether a look can start by itself, how many are left and, under `problem`, why one could not start or finish. `waits_until` is there while the agent rests at its limit, and says when it is tried again. With no approval, tell the owner a look is due or do one yourself with `guardrail.look`.

**How much to check before a release.** `recommended_level` suggests one of the [assurance tiers](assurance.md) and says why. The owner chooses. Choosing nothing changes nothing, and then every check runs before a release.

| What is known | Recommended |
| --- | --- |
| The project handles money or health records, or has to prove its checks to somebody outside | `regulated` |
| Errors would be noticed, their cause could be found and undoing a release has really been tried, and the project keeps personal details or decides who gets in | `standard` |
| The same three hold and none of these risks applies | `prototype` |
| One of the three is not shown, or nobody has said what the project handles | No tier. `missing` and `not_examined` say what is needed first |

The examining agent says in `handles` what the project handles and cites the source. A word in a file name can suggest money. It only makes the advice stricter, is marked as a guess and ends when an agent has looked. A written plan to undo a release does not count as a try, and neither does a vendor saying that its product can do it. A result, a release that the factory withdrew or a person's word does. `preview` is a ready `assurance.configure` request that only previews. `looser_than_recommended` marks a choice below the advice. A stricter choice is left alone. The tier covers the checks that the factory runs. The project's own pipeline changes only through a ticket, as described next.

For a project that was examined earlier, use `guardrail.look` with `all` once if `not_examined` stays filled.

**Changing the project's own pipeline.** For slow checks or checks that nobody acts on, the examining agent can offer up to five `options`. Each says in `effect` what happens to the checks before a release: `same` keeps them all, `later` moves one to after the release and `fewer` runs one less often or not at all. The owner picks one with `guardrail.choose`. That opens a ticket that waits for approval, and nothing changes before that. Where the owner has said yes to it, the factory also [picks some of these changes itself](ticket-start.md#the-factory-keeps-the-checks-fast): only those that cost nothing and keep every check. `later` and `fewer` need a chosen tier of `prototype` or `standard`. Without a choice, or with `regulated`, they are refused with `level_keeps_every_check`. So is an offer that an older version recorded without an `effect`. A strict tier does not have to be slow: splitting a run or not testing the same commit twice is `same`.

The agent that makes an offer also names its `effect`, and it can be wrong. So the level is part of the work itself. Without a choice, or with `regulated`, every ticket that somebody opens with `guardrail.choose`, for any question, has to show that no check which ran before a release was removed, runs later or runs less often. A ticket that the factory picked itself does not have to show that. Another agent has to find it instead, or the change does not go out. With `regulated` that is not enough, so the factory picks nothing there. The factory does not read the pipeline files to find out by itself. It relies on that proof and on your approval of the ticket. When the code host does not let the factory change pipeline files, the ticket says to hand the change to a person.

**How credentials are looked after.** Two questions under `secrets` ask whether a leaked credential would be caught. A third asks whether anyone knows where each credential is kept, who or what can use it, and how to replace it. A project can stop every leak and still share one key between its pipeline and its agents that never ends and that nobody knows how to replace. No product is required. A vault, a gateway or access that ends by itself can each be enough. Much of this leaves no trace in the source, so expect one plain question for a person. The report never holds a credential, its name or its address.

**How the project's own checks really ran.** The source shows which checks exist. It does not show that one takes hours, or that one has failed for weeks while changes kept merging. Two questions ask about that: whether the checks finish quickly enough to keep up with the work, and whether somebody acts when one fails. Without a result to go by, both stay `unknown`.

When the project's [GitHub App](operator.md) may already read checks, the factory reads the last eight weeks by itself before an examination, at most once a day. `guardrail.history` does it now. Otherwise use your own GitHub login. The command shows the summary first and keeps it only with `--record`:

```sh
millwright guardrail.history '{"project":"portal"}'
millwright ci history --project portal
millwright ci history --project portal --record
```

`check_history` in the report says for each repository when it was read, how long a change waited for its checks and what stood out under `noticed`:

| `noticed` | It means |
| --- | --- |
| `slower` | A check, or the whole wait, takes at least half as long again as it did in the first weeks. A check has to be a large part of the wait to be listed. |
| `more_machine_time` | Machines work at least half as long again for a change as they did in the first weeks. Only in a private repository, where that can cost money. |
| `waiting_for_machines` | A large part of the wait is for a free machine. |
| `not_waiting_for_machines` | Something got slower and machines were free, so more of them would not help. |
| `merged_while_failing` | Changes were merged while this check failed on them. |
| `keeps_failing` | The check has failed for days, on the main branch or on a schedule, without passing once. |

`machine_minutes` is how long machines work for a usual change: all jobs on one push, each rounded up to a full minute, and the jobs on the main branch after the merge. Jobs that run beside each other shorten the wait and not this number. `private` says whether the repository is private. There each of these minutes can cost money. It can still be free, for example on machines of your own or within what your plan includes. When no job says how long it took, `machine_minutes` is missing. That does not mean that it was nothing.

An empty list is not a verdict. A check that always took two hours did not get slower. The examining agent gets the whole summary in `check_history.json` and judges it for this project. No number of minutes is too long everywhere. Only `shipping.keeps-up`, `shipping.acted-on` and a question of your own in the place of one of them can cite it. It does not say whether anything else works, such as undoing a release.

`waiting_for` says what the newest commits really waited for. **The longest check is often not the one to make faster:** while others run beside it, no change lands sooner.

| `waiting_for` | It means |
| --- | --- |
| `checks[].saves_minutes` | How much sooner the results would be there if this check took no time, as an average for each commit. Parts of one run, or one test on several versions, count as one check, and `parts` says how many there are. |
| `checks[].runs_past_half` | The share of commits for which this check still ran after half of the wait. Where several have a high share and save little, only all of them together make a difference. |
| `nothing_ran_minutes` | Time within the wait in which no check ran at all. |
| `after_checks_minutes` | The usual time from the last result to the merge. Where this is most of the wait, no faster check helps. |

It looks at the last two weeks with enough changes. A commit that waited more than three times as long as usual, for example for a person's yes, is left out. A check that still ran when the change was merged counts only until then. `repeated_steps` in `check_history.json` lists steps with the same name in several jobs of one run, with the jobs and minutes. An installation may be done again there for nothing. Parts of one test run are not, although their step has one name.

The reader looks at up to ten merged changes and ten commits on the main branch from each week, so it says little about rare events. It sees the last result of a check on each commit, so a failure that was started again until it passed counts as passed. `enough` is false when there is too little to see a trend. `not_read` names what is missing, such as scheduled runs and the wait for a machine when access to Actions is missing. A history that cannot be read, or was read more than 30 days ago, is `unreadable` and says why. The summary keeps names of checks and leaves out names of branches and people and numbers of changes. Reading never starts a check or changes anything on GitHub.

To record one answer, use `guardrail.assess`. `leads` lists tools the source scan recognized. A lead never answers a question, and an empty list does not mean the need is unmet. Commands the scan could not classify are under `properties.custom`.

```sh
millwright guardrail.assess '{"project":"portal","question":"security.attack","state":"covered","importance":"high","why":"A scanner probes the staging site on every merge","evidence":[{"kind":"source","repo":"web","path":".github/workflows/scan.yml","line":12,"revision":"FULL_COMMIT"}],"expected":0}'
```

| State | Meaning |
| --- | --- |
| `covered` | The evidence supports the whole question. |
| `partial` | Some of it is covered. `why` says what is left. |
| `missing` | Someone looked and nothing meets the need. |
| `unknown` | Nobody has looked, the evidence no longer holds or the answer needs a person. |
| `not_needed` | The need does not apply here. `why` says so. |

The project needs a current index before an answer can be recorded. After an update of the factory with new rules for clues, the running service builds it again by itself, one project at a time and only when nothing else waits. When `next` starts with `refresh` and you don't want to wait, run `millwright ontology.index '{"project":"portal"}'`. It reads the mirror you already have. Use `project.refresh` when you also want newer source. Use the `revision` you read as `expected`. `covered` and `partial` need at least one piece of evidence. Other states can carry evidence too:

| Evidence | Fields | Grade |
| --- | --- | --- |
| `source` | `repo`, `path`, `line` and the current mirror `revision` | `declared` |
| `check` | `id` of a registered check or configured rule | `declared`, or `verified` once the controller has seen it catch a planted fault |
| `run` | `ref`, `at`, `until` and `caught`: `planted`, `real` or `nothing` | `observed` if it caught something, otherwise `declared` |
| `host` | `repo`, `setting`, such as `merge.checks`, and the `value` you saw. The factory adds when it read it | `declared` |
| `statement` | `from` the `client` or a `vendor`, `note`, `at` and `until` | `stated` |

Any of these can also say when the safeguard runs, with `"runs":{"when":["push"],"stops":true,"skippable":true}`:

| `when` | It runs |
| --- | --- |
| `agent` | While an agent works |
| `commit`, `push` | Before a commit or a push |
| `post` | Before a comment or message is posted |
| `pull_request` | On a pull request |
| `merge`, `main` | Before or after a merge |
| `deploy` | Before or after a deployment |
| `schedule` | On a schedule, with `every_days` if known |
| `hand` | Only when somebody starts it |

`stops` says whether a finding stops the work, and `skippable` whether somebody can get past it. Leave out what nobody could tell. In the report, `when` lists the times for each question, earliest first. An empty list means that nobody wrote it down, which does not lower the answer.

There is no time at which something has to run. The agent judges whether it is in time for the need. A scan for credentials that starts after a push to a public repository is too late to prevent a leak. A load test before each commit would be a waste. A schedule in a file does not show that it still runs, so the agent looks for a recent run. [Assurance](assurance.md) decides what blocks a release. This report only describes what is there.

`seen_working` is true only for `verified` or `observed` evidence. For a `covered` answer it looks at the recorded evidence alone, so the factory's own partial cover cannot prove a wider claim. A check can exist, report success and inspect nothing. The controller does not contact the address in `ref`. It records what the agent reported. Times are UTC seconds, and `until` can be at most 400 days after `at`. Keep names, credentials and private details out of `why` and `note`.

**Settings that only the code host shows.** Whether a check is required before a merge stands in no file, and it changes without a commit. The factory reads these settings itself for a project that somebody examines: before each look and once a day, with the [connection](factory-github.md) it already has. Nobody is asked for them.

| `setting` | What it says |
| --- | --- |
| `merge.checks` | The checks, workflows, scans and deployments that must pass before a merge to the main branch |
| `merge.skip` | Who can merge although such a check failed: `nobody`, `administrators` or `everybody` |
| `merge.approvals` | At least how many others must approve |
| `secrets.scan`, `secrets.push` | Whether the host looks for credentials, and refuses a push that holds one |
| `dependencies.alerts` | Whether it reports known holes in dependencies |

Cite one as `{"kind":"host","repo":"web","setting":"merge.checks","value":["build"]}`, with the value you saw. In the report of a look, leave the value out: the factory knows what it showed.

An answer that cites a setting is looked at again when the setting changes, and so is one that did not know of a setting when it is switched on. A report is held against what its look showed: an answer that cites a setting which changed in between is refused (`stale_source`). A reading counts for seven days. After that, or when the connection may not see a setting, it is `unreadable` with the reason, never off. On GitHub the connection needs `contents` to read, which `checks` and `fetch` include. It sees the required checks. It sees who can skip them, and how many must approve, except where GitHub shows those only to administrators. GitHub also shows the last three settings only to administrators. The factory does not take that access, so for these look yourself or ask the client. Alerts and their content are never read.

When the project takes in another repository, every answer is looked at again with the reason `new_repository`. What was `covered` is `partial` until then, because nobody has looked there yet.

Some answers are not in the code. A yearly penetration test may leave no trace. Record `unknown` with a plain question in `ask_client`, ask the client, then record what they say with `guardrail.correct`.

The factory adds what it does itself, such as the credential scan on every candidate, a bound [independent review](code-review.md), controls that caught a planted fault and new sessions that finished [intake](intake.md) cleanly. These cover only changes the factory delivers, so on their own they make an answer `partial`.

**Correct.** Agents examine the project. A person only says what they got wrong, in their own words and without evidence. "We use something else for that, you missed it" is enough:

```sh
millwright guardrail.correct '{"project":"portal","question":"running.alarms","state":"covered","said":"We page the person on call. You missed it.","look_for":["pagerly"],"expected":1}'
```

Their answer counts at once and `next` asks an agent to look for proof. `said` holds their words, and `standing` says how they compare with what agents found:

| Standing | Meaning |
| --- | --- |
| `unchecked` | No agent has looked since. |
| `agrees` | The evidence supports the same answer. |
| `unconfirmed` | An agent looked and found no proof. The person's answer stands. |
| `limited` | A check cited for this question missed a planted fault, or the factory covers part of it. The state is `partial`. |
| `unsupported` | They answered from evidence that has since changed or run out. An agent looks again. |
| `disagreement` | New evidence says otherwise. The state is `unknown` until the person says which is right. |
| `expired`, `new_risk` | Ask the person whether it is still true. It lasts 180 days unless `until` says otherwise. Nobody is asked while the evidence agrees with it. |

A later look never replaces a person's answer, including one recorded as a `statement` from the client. Citing an older statement does not either. Citing the same words with a new date and another state does not count as a new answer. A question that takes the place of another shows what the person said about either. The newer answer counts and `before` shows the other. Finding nothing is not evidence against them. Their word alone never makes `seen_working` true, hides a missed fault or removes what the factory does itself. Send `unknown` to take a correction back.

Version 1.40.46 and older do not know corrections. When an update is rolled back to one of them, only read answers until it is updated again. If somebody records an answer there anyway, a version after 1.40.48 finds the correction in the history, uses it again and shows both. Look through `people` and `said` after such a rollback before you record more.

`limited_by` names the checks that missed. Leaving one out of a later answer, renaming it or removing it does not lift the limit. A later catch does. If a check was cited for the wrong question, the person can say so with `"unrelated":["check-id"]`.

`look_for` lists names an agent should search for next time. Other projects see the names in a call only when that same call says `"shared":true`. Use it for public products, never for a client's own systems.

`people` counts the answers a person `confirmed`, the ones they `corrected`, the ones they `told` us before any agent had an answer, and the ones they have left `unreviewed`. Many corrections mean the examination is not good enough. Few corrections mean little while most answers are unreviewed.

**Report.** Lead with the gaps that matter to this project. Say what is covered and whether anyone has seen it work. Do not read the client the whole list. Formal verification can suit a payments ledger and waste money on a brochure site.

**Offer.** For a gap the client cares about, record up to five `options` with the next `guardrail.assess`. Each has an `id`, `title`, `tradeoffs` (at most 600 characters) and `spending` (`none`, `required` or `unknown`). Then record the client's pick:

```sh
millwright guardrail.choose '{"project":"portal","question":"load.capacity","option":"nightly","expected":2,"respondent_kind":"human"}'
```

A pick opens one unapproved ticket. `next` shows `approve` until someone authorizes or cancels it, then `wait`. Recording the pick does not approve the work, change policy or permit spending. Use `none` when the client declines. The gap stays visible and stops asking for attention. Low-importance gaps are counted and stay out of `next` unless the client picks an option.

Looking again keeps the client's decision. An open ticket stays attached until it closes, even if the options are reworded or the question is replaced. A decline lasts until the client picks something else, the need is covered or the project takes on a new risk that bears on it.

### Would we know if a change made things better?

A project can have every safeguard and still nothing to improve against. `running.outcome` asks whether anyone would notice that a change made the product better or worse for the people who use it. Product analytics, support requests, sales or a regular survey can all answer it.

The agent looks first and does the work. It says what is measured already, and proposes one to three measures that fit what the product is for. A number that is only collected, with nothing to compare it with or nobody looking, is `partial`. `not_needed` is a fine answer, for example for a tool that three colleagues use.

A proposal is one of the `options` and also has a `measure`:

```json
{"id":"finished-bookings","title":"More people finish the booking they started",
 "tradeoffs":"Fits what the product is for. The events exist since May.","spending":"none",
 "measure":{"metric":"booked","denominator":"started","cohort":"web","source":"events table, src/track.py",
  "window":86400,"min_sample":200,"baseline":0.31,"guardrails":{"cancelled":20},
  "privacy":"Counts only, no names","stop":"More cancellations than allowed"}}
```

`guardrails` is the counterweight: what must not get worse meanwhile. A measure without one is refused, because one number alone can always be made to look good. The limit is a number of counted cases and not a share, so it has to fit `min_sample`. `baseline` is today's value. The agent leaves it out when it could not read it.

The owner only says which measure matters, with `guardrail.choose`:

- **With a baseline,** the measure becomes the [objective](economy.md#objectives-and-local-feedback) `PROJECT-ID`, for example `portal-finished-bookings`. Nobody enters it again. Change it later with `objective.set`.
- **Without one,** the pick opens a ticket to find today's value first.

From then on the objective answers the question: `partial` while there are too few numbers, and `covered` once it is measured, also when the result is worse than wanted. `mission status` says the same and names what is still missing. If the project already has an objective that says how people are doing, list its ID in `objectives` with the answer. One about the code or its checks does not count.

None of this lets anyone read a client's numbers or add tracking to a product. That needs the client's permission.

### Questions are open

Add a question with an ID in one of the areas and its text in `ask`, such as `behavior.ledger` with "Do totals always balance?". Set `replaces` to swap out a starting question that is too broad, or to `null` to bring it back. One question can replace a starting question. To split it further, add the others without `replaces`. Leaving out `ask`, `replaces`, `importance` or `options` on a later answer keeps the earlier value. Mark a question `not_needed` instead of leaving it unanswered. If a later version starts to ask something under a name your project already uses, your question keeps its text, its answers and what it replaces. Add the new one under another name if you need both. Version 1.40.49 did not do this yet for `running.cause` and `security.entry`. If your project had its own question under one of these names and it was answered again on 1.40.49, `history` still shows the original text. Ask the person again and record what they say with `guardrail.correct`, or take the answer back with `"state":"unknown"`.

### Answers age

`next` asks for another look (`recheck`) when a cited line disappears, a cited setting of the code host changes or can no longer be read, a dated answer expires, a planted fault survives, a new kind of tool appears, the chosen work finishes, or a need that was ruled out, declined or ranked low meets a new risk such as payments. A cited line keeps its credit when it moves or is reindented inside the same block. The same command in another job does not count. If a block repeats the line and one copy goes away, look again, because it could be the one you cited. Until someone looks again, an answer that lost all its evidence reads as `unknown`.

A pass counts only for the revision it ran on. A missed fault stays on record through later commits until a later baseline measurement catches one for the same case. Renaming or removing the case does not clear it. A check that missed can support at most a `partial` answer.

To make a mission depend on an area, add `{"kind":"guardrail","id":"secrets"}` to its [needs](readiness.md). An area can show one row for a person and one for an agent. Otherwise readiness is unaffected.

## Inspect the measured evidence

The rest of the report compares the project's declarations with the checks that the controller can verify.

Check `index` and `pins` first. A mirror change, a prior parser or an unavailable index prevents current credit. A missing repository gives partial evidence. Refresh the project through its normal authorized process. Local edits outside the mirror are outside this comparison.

| Property state | What the evidence supports |
| --- | --- |
| `present` | At least one applicable blocking check has a matched positive and negative control. Read its scope before relying on it. |
| `weak` | There are declarations or configured checks, but the evidence falls short. A zero coverage floor or a surviving planted fault also gives this result. |
| `absent` | No recognized source in the indexed material, with no recorded gap in that scan. This describes the local search only. |
| `unknown` | The evidence is incomplete or the control may exist elsewhere. An empty repository cannot resolve external reviews, monitoring or recovery practices. |

For example, a workflow running a test command is a lead. The project may allow it to fail. The controller can credit a [required case](test-effectiveness.md) only against its own current baseline with a passing example and a detected fault. A cached run, a missing log, a stale verifier or an inconclusive mutant earns no such credit. A test that calls the right function but checks a constant can pass the ordinary example and miss the fault.

Use `properties` to inspect sources, stages, exceptions, thresholds and attached controls by property. A single tool can guard several properties. Unclassified commands stay under `custom`. Repository names, revision pins, file and path digests, line numbers when known, and report IDs support review without reproducing commands or matched text. Use the [inventory](quality.md) to locate a declaration. Up to six examples are shown per property alongside counts. Counts describe observations and may overlap. They do not count independent protections.

The scan recognizes common literal declarations. It cannot resolve every script, delegated workflow, runtime substitution, branch rule or external service. A configured quality pack proves specific rules only on its registered inputs. A new-finding rule permits some inherited findings. One verified rule does not imply complete coverage of a language, repository or customer journey. A negative Jest threshold is a count of permitted uncovered items. It is not interchangeable with a percentage.

`changes` compares the last distinct indexed revisions using the same parser. A declaration can disappear from view because it moved or became opaque. Inspect the evidence before concluding that enforcement changed. The floor comparison requires a single comparable nonnegative setting on each side. Reindexing the same revision preserves the comparison.

## Choose the next experiment

Check `history` for the latest 24 records of each kind, ordered by last write. Updating an old incident can bring it back into the sample. This order cannot define a chronological holdout. It lists incident and withdrawal leads separately. For an attributed escape, verify the incident, the first recorded escape, the completed periodic trace and its original snapshot, the adjacent release manifests, pins and both run logs. A passing predecessor and a failing release narrow the interval. Several commits or repositories can still be responsible. An absent or inconsistent input leaves attribution unconfirmed.

Each proposal comes from measured evidence: an attributed escape, a surviving planted fault, a zero floor, a lower floor or a declaration that disappeared. An unrecognized tool is a question for `areas` and produces no proposal. Each proposal has an unapproved ticket draft. Review the incident already opened by periodic checks before filing work. Prefer the earliest reliable check for the outcome at risk. Proposals with an attributed escape come first. Mission and path signals order `next` instead: after the kind of step and its importance, areas that a risk such as payments bears on come first. A payment path can justify an earlier check than an internal sample. A path name is a reason to investigate. It grants no authority. Unknown costs remain null until measured.

Replay the same proposed check on affected source, its correction and independent clean changes. Keep setup errors separate. Count distinct failures, erroneous blocks and review time. Separate retrospective examples from later cases that were unavailable during design. Measure the tradeoff again on those later cases before changing placement.

For configured rules, read the observation and graded outcomes under each control. Unobserved or ungraded findings cannot demonstrate a low false-positive rate. Pack time is shared across rules and must not be added once per rule. Use [rule evaluation](quality-learning.md) for independent review, held-out results and reversible retirement. The report grants no exemption and makes no placement or retirement decision.
