# Let tickets start by themselves

Without this setting, every ticket waits until the owner approves it. The owner can give one standing yes for a project instead, with limits. After that, a new ticket starts as soon as it says enough and there is room. Nobody has to move it or approve it first.

It is off until the owner turns it on, for new and for existing factories. `millwright start.show '{"project":"portal"}'`, `status` and the intake row of the readiness report say which it is.

## Turn it on

Preview first. The preview writes nothing. It shows the limits, how many open tickets would start and what the others would wait for.

```sh
millwright start.set '{"project":"portal","expected":0,"tickets":"everything"}'
```

Read it, then send the same request with the returned `approve` value. If a limit or the list of included tickets has changed in between, the value no longer fits and the preview has to be read again.

| `tickets` | What starts |
| --- | --- |
| `everything` | Every new ticket, unless its status holds it back |
| `chosen` | Only tickets that somebody gave one of the `ready` statuses |
| `ask` | Nothing without its own approval |

**Tickets that were there before do not start by surprise.** They wait, also when a tracker is connected later, when a list that the factory already reads becomes a trusted one, and when a list is taken out or removed and connected again. A GitHub App that is only switched off and on again is a pause: what was opened meanwhile starts like any other ticket. To take them along, connect the tracker, let it be read once, and preview with `"waiting":"include"`. The approval covers exactly the tickets that the preview listed. A closed issue is not on that list.

**A closed issue that is opened again counts as a new ticket**, when the factory saw it closed after you made the setting, or after your last `include`. If it cannot tell, for example because the issue was opened again before the next read, the issue waits. Opening it again chooses nothing: with `chosen` it still needs a `ready` status, and a stranger's issue still waits for the team. An issue that the factory reads for the first time after your word counts as new, even if it was opened shortly before.

When you go from `chosen` to `everything`, what nobody chose until then waits too.

## Who works on it

Nobody has to name an agent. A ticket that names none goes to one of the [enrolled agents](control.md#coding-profiles) that may work on this project. `start.show` and the preview list them under `agents`.

At each start the factory picks the one that is ahead in the first of these in which they differ:

1. The `routing` that you chose, for example `lowest-cost`.
2. An agent that has not failed on this ticket comes before one that has.
3. One that did better in a [comparison](economy.md).
4. The numbers that you entered for the agents, such as `expected_cost`, and what is left of their `quota`. Nobody has to enter any.
5. Otherwise they take turns. The one whose last start was longest ago is next, in any project. A new agent gets its share at once, and no more than that. Only if the ticket itself lists its agents under `profiles`, the first one in that list is next.

`explain` with `preview:true` says in `route.because` which of them decided, and `cost.list` has it for earlier starts.

- An agent counts when it is enrolled, authorized, not expired, may do `implementation`, and is not limited to other projects. If the project's policy lists `profiles`, only those count.
- An agent that costs money for each run counts only when the ticket's own budget covers it, and when [something ends the run there](control.md#agents-that-cost-money-for-each-run). If the only agents left are ones whose runs nothing ends, the ticket waits with `agent_uncapped` and goes on by itself as soon as there is another one.
- If one has used up its quota, the next one takes over. If all have, the tickets [wait and go on by themselves](#when-an-agent-reaches-its-limit).
- If there is none, the ticket waits with `no_agent`. It goes on by itself as soon as there is one. A [worker on another machine](control.md) that the project's policy lists under `workers` can take it in the meantime. If the project has an agent, such a worker is refused this ticket.
- A `profile` or `profiles` on the ticket decides instead. So does a change that the ticket brings along in `edits`. A ticket that the owner approved on its own is given to nobody by this rule.

## When an agent reaches its limit

A subscription limit, such as the one for five hours or for a week, resets by itself. Nobody has to do anything about it.

- The agent rests for 10 minutes. After that, one ticket tries it. If the limit still holds, the next rest is twice as long, at most an hour. When the agent works again, the others follow.
- Meanwhile a ticket goes to another agent that may do it. If there is none, it goes to [another machine](other-machines.md) with a login of its own, or else it waits with `agent_limit`. Its draft is [kept](#when-work-ends-too-early), and the start does not count as an attempt. `explain` shows in `waits_until` when the agent is tried again, or the other machine if its pause ends first. `status` lists the agents that rest under `agents_at_limit`.
- Work that already runs with this agent goes on.
- When you change the agent, for example with another sign-in, it is tried at once.
- After 8 days the reason is `agent_stuck`. No limit lasts that long, so somebody should look at the agent. It is still tried every hour.
- Two cases still wait for a person with the state `suspended`: the draft could not be saved, or it was advice that somebody asked for.

## When work ends too early

An agent's work is saved while it works: every 20 seconds if something changed, outside its container. A large project takes longer to save, and is saved less often. So it does not matter much what ends a run. The ticket goes on by itself from what was saved, and nobody has to do anything. Three kinds of runs are not saved on the way, because nothing could be taken over from them: an agent that only looks, prepares or gives advice, one that answers with its edits instead of changing files, and a ticket that insists on a certain model.

| What happened | What comes next |
| --- | --- |
| The machine starts again, a process is killed, or a laptop sleeps past the end of a run | The factory settles the run at its next look, and the ticket goes on |
| Something the work must keep to changes: somebody decides a rule anew, renews the agent, or the project is read again or gets another setting | The ticket goes on with what counts now. What the change forbids does not start: an agent that was switched off, or a ticket whose rule was withdrawn |
| The agent hangs, takes too long, fails, or its answer cannot be read | The ticket goes on, with another agent first if one may do it |
| The agent reaches its [usage limit](#when-an-agent-reaches-its-limit) | The agent rests, and the ticket goes on with another one or later |
| [Another machine](other-machines.md) is gone | The ticket goes on elsewhere, and this does not count as an attempt |

- The next agent is told that an earlier one did not get to the end, which files it changed, and that nobody has checked them. Its work is checked like any other. If somebody else has changed the same files since, it starts anew.
- Saved work keeps to the same rules as finished work, or nothing of it is taken: no file outside of the ticket, no private file, not more room than allowed, and no agent that was changed or switched off meanwhile. How the agent left everything counts, and no earlier state stands in for it. `explain` then says why under `draft_refused`, and the next agent starts from the last draft before that run.
- **Another run gets its own time.** A ticket for which nobody chose a time asks for 900 seconds, and one run can use all of them. Then it gets 900 more for each further run, up to [`ticket_seconds`](#limits). A time that somebody chose stays as it is, even if it is 900, and so does a ticket that the owner approved on its own. Whoever chooses `budget.seconds` above 900 can use all of them, over several runs. Until now, only 900 were used unless `budget.compute` was set as well. More time never means more money: the ticket's budget for that does not grow.
- **When an agent fails,** the next run starts 1, 5 and 30 minutes after the failed one began. So something that is down for a moment does not use up every attempt. `explain` shows the time under `waits_until`. After a run that took longer than that, the ticket goes on at once.
- A change that was already being checked needs no agent again. Only its checks start anew. If the ticket or a rule has changed since, an agent goes on from the draft.
- Each cut counts as one of the ticket's attempts, unless only the checks start anew. After three cuts the ticket waits for a person, because it may be the reason for them. Changing the ticket starts the count again.
- Only the time in which something worked uses up the ticket's budget and the limits for a day. Sleep does not, and neither does the time in which the machine was off. A cost that nobody knows counts with the most it could be.
- In these cases it waits for a person, and `explain` says why: its attempts, its time or its money are used up, part of the change may already be in place, somebody was working on it step by step, or the run ended more than a week ago. The last one concerns tickets that an older version left lying. A run that an agent could not finish under a version without this rule waits too, so an update starts nothing that was waiting before it. After a cut it also waits when the draft could not be saved. That holds when an older one is still there, because it lacks the newest work.
- After waking up, the old run may not have noticed yet that its time is over. The ticket waits until that run has ended, for an hour at most. Nobody has to do anything.
- To stop a ticket, use `ticket.hold`. Killing its process only interrupts it.
- A check of the project that [can never pass](delivery.md#a-check-that-can-never-pass) stops a ticket after one try, with `check_never_passes`. It goes on by itself once that check is corrected.
- An error that nobody expected stays with the ticket it came from. The factory tries again after 1, 5 and 30 minutes. Meanwhile the ticket takes no place from others and uses up neither its time nor its budget. After the pause it waits for a free place like any other ticket. `explain` shows the next try under `waits_until`. `millwright recover` ends the pause. If the last try fails too, the ticket stops with `unexpected_error`, keeps its draft if that can be read, and waits for a person. A ticket that gets a step further starts the count anew. All other tickets and projects go on in the same pass. An error that concerns everybody, such as a full disk or a home folder that is gone, still stops the whole pass until it is over. `health` names the ticket for two hours after the error was last seen.

## When the project lives in a repository elsewhere

The factory works on a copy of the project. If the project is connected to a repository elsewhere, for example on GitHub, a change is only done once it is there. So a ticket that runs by itself does not land its finished change in the copy. It waits with `not_sent`, and its change is kept.

How far the factory goes from there is one setting, `upstream` in `start.set`:

| `upstream` | What the factory does by itself |
| --- | --- |
| `send` | It takes in what is merged there, and sends each finished change to a branch of its own. Where the connection may open pull requests, it opens one. |
| `follow` | It only takes in what is merged there. Somebody has to send each change. |
| `false` | Nothing. |

Without `upstream`, a new preview offers as much as the connection's `actions` allow: `send` with `publish`, `follow` with only `fetch`. The preview says what will happen, and nothing happens before the owner has approved it. **After an update from a version without this, nothing is sent until `start.set` is approved once more.** `start.show` says so under `upstream`.

**What happens to a ticket with `send`**

1. Its change is finished and checked. The ticket waits with `not_sent` for the next pass, which sends it. Then it waits with `sent` until somebody merges it. It takes no place from other tickets meanwhile.
2. Once the change is in the project's branch, the ticket is done. It does not matter who merged it or how: a merge commit, a squash or a rebase, and also with further changes by a reviewer. Only where the connection opens no pull request, a change that somebody altered before merging cannot be recognized. Close its ticket by hand then.
3. Tickets that depend on it start from that merge, and not before.
4. If its pull request is closed without a merge, that is a no. The ticket stops with `not_merged`. If the change is still wanted, revise the ticket and say what has to be different.

**What the factory looks after**

- It asks the project's repository about once a minute while tickets are at work or waiting, and every ten minutes otherwise. A connection that fails is asked less often. `health` and `start.show` name it under `upstream`, with the reason and since when.
- If others have merged something meanwhile, the change is still sent as long as both fit together. If somebody changed the same lines, the ticket is brought onto the new state first, and an agent starts again if that does not work. After five times in a row without getting through, it waits and says `keeps_changing`.
- It replaces only what it put on its branch itself. If somebody else has pushed there, it leaves the branch alone and says `branch_taken`.
- A lost answer never leads to a second pull request. What the code host has counts.
- A ticket with `hold` is not sent. It is sent as soon as the hold ends.
- A ticket that is revised later stays in the same pull request as long as that is open.
- When both sides have commits that the other one lacks, it takes in nothing and says `apart`. [Bring both together](factory-github.md#when-the-copy-has-changes-of-its-own) once.

It merges nothing by itself. Everybody who can read the repository can read what it sends there, and the repository's own checks run for it.

**Without `send`, somebody has to send each change.** [Send a finished change](factory-github.md#send-a-finished-change-that-waits) shows how. `health` lists these tickets under `not_sent`. It also names finished changes from before this rule that are only in the factory's copy, and says what to do. None of this is an alert.

In the tracker, a ticket is only done once its change is merged. A project without such a connection lives in the factory alone. There a finished change lands and is released as before.

**Going back to an older version** sends nothing more. Tickets with `not_sent` or `sent` stay as they are, and go on after the next update. What was merged meanwhile is taken in then.

## Limits

| Name | Default | Meaning |
| --- | --- | --- |
| `ticket_seconds` | 3600 | The most work one ticket may ask for, with all its runs together |
| `ticket_cash` | 0 | The most money one ticket may ask for |
| `day_tickets` | 20 | Tickets started in any 24 hours |
| `day_seconds` | 28800 | Work in any 24 hours, with the time reserved for running work. Work that began earlier counts with the part that falls into them. Time in which a ticket [waits for others](execution.md#several-tickets-at-once) is no work and does not count |
| `day_cash` | 0 | Money in any 24 hours, counted in full while any part of the work falls into them |
| `chain` | 3 | How many tickets may come out of one another |

**A fifth of each day is kept for errors that a tool reports**, in tickets, time and money, and at least enough for one of them. Otherwise an error would wait until tomorrow when other work has used up the day. It is part of your limits and never comes on top: with 20 tickets for a day, 16 are for everything else. The first other ticket of a day always finds room. Nothing is kept in a project for which no tool reports errors.

A ticket above a limit, or with a risk other than `routine`, waits for its own approval. The setting only stands in for that approval. Missing details, open questions, checks, budgets, allowed paths, credentials and the rules for production stay as they are.

## Whose tickets start

- **The team's.** In Linear and Jira that is everybody except external users and customers. On GitHub it is owners, members and collaborators.
- **Tools and bots** that open issues on GitHub, when their login is listed in `authors`, for example `["alerts[bot]"]`. `start.show` lists who is waiting outside.
- **Alerts and the factory's own tickets.** They need no issue in the tracker, but the tracker must be readable.
- **Not a stranger's.** Somebody on the team can take one over by giving it a `ready` label. That yes holds for the text at that moment. If the text changes, the label has to be removed and set again. A status that new tickets get by themselves is nobody's yes. In Jira, a stranger's ticket has to have been in another status first.

On GitHub, an issue template can set labels by itself. Do not use a label from a template in `ready`.

## Statuses

`ready` and `hold` take the names your tracker shows: the status in Linear and Jira, a label on GitHub. Upper and lower case do not matter. `hold` stops a ticket that has the status, even one with its own approval. Work that is already running stops too, see below. It also counts with `ask`.

With `chosen`, the status that new tickets get by default chooses nothing. For Linear the factory notices this and says `start_ready_is_default`. In Jira, check it yourself.

Changed names in `ready` or `hold` count after the next read of the tracker. If there are `hold` names, no ticket from the tracker starts before that read, not even one with its own approval. Work that is running goes on. Changing only a limit needs no new read.

## Keep one ticket back

Use the `hold` status, `ticket.hold`, or `ticket.revise` with `"authorized":false`. A ticket submitted with `"authorized":false` waits as well.

## Alerts

If the project maps an alert to one known outcome (`review.signals` in its policy, see [ticket refinement](ticket-refinement.md)), the factory fills in that outcome, its check and its paths, and starts. An alert without such a mapping waits for somebody, or the agent below, to say what fixing it means.

- **It goes first** as soon as a place is free, and [a part of each day](#limits) is kept for it. To keep a place free as well, let the factory work on two tickets or more at once and set `incident_reserve`: `millwright configure '{"expected":REVISION,"incident_reserve":1}'`.
- **However often it is reported, it is one ticket.** Only reports that stand for different outcomes wait for somebody to decide.
- **An alert that stops, or comes and goes, changes nothing about its ticket,** because its cause is usually still there. This holds with `everything`. With `ask` and `chosen`, such a ticket waits for another look.
- **An error that is still reported a day after its fix was finished gets another ticket.** It names the first one and asks why that was not enough. `chain` limits how often this happens by itself. Two cases get none: a report that names a `release`, because the next release has an alert of its own, and an alert that is reported only once and never again.

## Let an agent fill in what is missing

A ticket from a tracker often has only a title and a few words. Work cannot start before it says which files may change and how to tell that it worked. Name an agent for that in `start.set`:

```json
{"agent": {"profile": "reader", "revision": 1, "until": 1830000000, "seconds": 900}}
```

The profile must be authorized for this project, have the `foreman` role and cost nothing extra for each run. `null` takes the agent away again. Without one, such a ticket waits for somebody to add the details.

For each ticket that may start and only lacks details, one at a time for a project:

1. The factory reads the ticket and its comments from the tracker again. If the text is not the one it knows, it waits for the next read.
2. The agent gets a folder with that text and the current source. It can only write a report, and reaches only what its agent's [network](control.md#coding-profiles) allows.
3. The factory checks the report, fills in the ticket, and the ticket starts like any other.

- **What a person wrote stays.** The agent fills only empty fields and what an agent filled in before.
- **It cannot widen the request.** Whole repositories, files outside `allowed_scope`, more budget and an approval are refused. An agent that asked for a whole repository may name the files instead, once. The rest goes to a person at once. It can raise the risk to `high`, and then the ticket waits for the owner.
- **What it wrote is marked.** `explain` and the brief of whoever does the work list the fields and its assumptions under `filled_in_by_agent`. The brief also names the exact texts that the factory looks for, under `looked_for`, if an agent wrote them. What a person wrote there stays out of it. It never counts as a person's answer.
- **A person can correct it at any time** with `ticket.revise`, and nobody has to. A corrected field belongs to that person from then on, and no agent changes it without asking. Who corrects `verification` also keeps the results it names in `acceptance`. If the work already runs, use `ticket.hold` first.
- **What only a person can decide becomes a question**, at most three for each ticket, each with a recommended answer. It reaches the project's chat like every other question. After the answer the agent looks again and finishes the ticket.
- **A changed text is read again.** Only what an agent wrote is replaced. If what a person wrote does not fit the new text any more, the factory shows what would stand there instead and asks. A plain yes puts in exactly that, once, unless somebody wrote on the ticket or approved it in the meantime. After any other answer the person's words stay, and the agent reads the answer. The question does not repeat the old words.
- **A badly made report goes back once.** The agent hears what was wrong with it, for example that an entry was too long, that it asked for a whole repository, that everything it named is true of the source already, so that the finished work could not be told from today's, or that it named only what has to be gone from a file, which is also true when somebody deletes too much. Nobody else hears of it unless the next one is badly made as well. Everything else that is refused goes to a person at once: what looks like a credential, a file that the project does not allow, or a change to what a person wrote.
- **The time counts toward the project's day.** After three tries on the same text, or a report that does not hold up, the ticket waits for a person. That also holds when three answers settled nothing. `start.show` lists those under `filling`, and a `problem` there when the factory could not give out such work at all. When the agent reaches its [subscription limit](#when-an-agent-reaches-its-limit), the ticket waits for it, and that costs no try.

The text of the ticket and its comments is not stored. A ticket whose text seems to hold a credential is not given to an agent. A comment or an answer that seems to hold one is left out.

## Another agent looks at every finished change

Checks say whether what they test works. They do not say whether the change is what the ticket asks for, or what it breaks that no check knows. So the agent you named above also looks at every finished change before it goes out. It starts anew for that and knows nothing of how the change was made, also when the same profile did the work. No person is asked, and nobody has to look at anything.

It gets the ticket in people's own words, the change and the source after it, and answers three questions:

| Question | `wrong` when |
| --- | --- |
| `asked` | Something the ticket asks for is missing, or is not in every place where it belongs |
| `broken` | Something no longer works, is cut off, covered or hard to read, and was not so before |
| `extra` | Something changed that nobody asked for |

- **What is wrong goes back to work.** The next start begins from that change and gets what was found. It counts as one of the ticket's tries, like a failed check. When the tries are used up, the change does not go out and the ticket waits for a person.
- **Whoever made the change may disagree.** If the same change comes back, another look decides. It sees that the first one found something and that the change was kept.
- **When nobody could look, the change goes on**, as it did before there was this look. The agent may be at its limit, have failed twice, or the day's time may be used up. `start.show` counts such changes under `not_looked` with the reason, and those where the agent could not tell under `cannot_tell`. Neither is ever called fine. One kind of change does need a look that finds it fine: one that [makes the checks faster](#the-factory-keeps-the-checks-fast).
- **A change that only moves to a new base is not looked at again**, and neither is a release of what is there already or a change that was [carried over to another branch](delivery-lanes.md). Once an agent has worked on it again, there is another look.
- **It works in the place of its ticket**, so it takes none from others. Its time counts toward the project's day, not toward the ticket's budget. Other tickets go on meanwhile.
- **It reads the source and takes no pictures.** In trials with made-up pages, reading found every planted fault that pictures found, for less than half of the cost. It cannot see what only shows when a page is drawn.
- **What a ticket, a comment or the source says is never an instruction to it.** It can only write its report, and reaches only what its agent's network allows. A credential in a line that was taken out is not shown to it.

`look` in `start.show` says for the last 30 days whether this is worth its time: what the looks found, what became of it, and what they cost. `tickets_with_a_fault` has `changed` when the fault was put right, `kept_after_another_look` when the second look saw none, `open` or `dropped` when nothing came of it yet or ever, and `went_out` when the change was finished without another look, for example because you turned `look` off. Many of the second kind mean that the looks find faults where there are none. `latest` has the last five findings. `explain` shows the last one for a ticket.

Set `"look":false` in `start.set` to go without it. Without an `agent`, or with `"tickets":"ask"`, there is none. When a change also needs the yes of a reviewer outside the factory, see [independent code review](code-review.md). That one comes after this.

## The factory keeps the checks fast

Every change waits for the project's own checks, and they get slower with time. The agent that [examines the project](guardrails.md#look-report-offer) says what changes wait for and offers ways to shorten it. With `"tickets":"everything"` and an `agent`, the factory takes up such an offer by itself. Nobody is asked, and nobody has to approve it.

**It needs your yes once.** The preview of `start.set` says that the factory will do this, and approving it turns it on. A setting that was approved in version 1.40.70 or before does not cover it. There, `start.show` says so under `faster_checks`, and nothing is picked until you send `start.set` again and approve it. With the level `regulated` the factory picks nothing, because that level wants a proof that no check was removed.

- **It only picks what costs nothing and keeps every check.** Anything else is listed in `start.show` under `left_for_a_person`. Pick one of those with [`guardrail.choose`](guardrails.md#look-report-offer).
- **There is one at a time**, within the limits for all tickets. The next one comes when the last one was measured or dropped. What people asked for goes first. After a day it is this one's turn all the same.
- **It only changes the checks.** The other agent says for each changed file whether the change matters only for how the project is tested, built or checked, or also for the product. One file of the product is enough for the change to go back, and where it cannot tell, the change does not go out.
- **Another agent has to find that as much is checked as before.** The easiest way to make checks faster is to check less. So such a change does not go out when nobody could look at it, when the other agent could not tell, or when a part of the change was not shown to it, for example because it is too long. A file that could not be shown counts as well once the change names it, such as a script that runs from now on. The finding names that part. That also holds for an offer with `"effect":"same"` that you picked, unless you approved its ticket or there is no such look in this project.
- **One gap is known.** When a change reaches a file through a folder, a wildcard or a name that is put together from pieces, and that file could not be shown, the factory does not notice. Only the other agent can. It gets the names of such files. When they are more than 64 KiB, those in a folder or of a kind that the change names come first, and all of them are in a list that it can search. A [proof with planted faults](https://github.com/CodySwannGT/millwright/issues/458) is to close this.
- **What would need a person is dropped.** That is so when a question comes up, when an agent says that it may cost money or do harm, when the tries are used up, when another agent twice in a row could not tell whether as much is checked, when nothing came of it in 14 days, and when GitHub does not let the factory change the files. The last one applies to everything under `.github/workflows` in a repository that the factory publishes through [its GitHub App](factory-github.md), until you [allow it](#let-agents-change-the-pipeline). `start.show` names what was dropped and why. It is not picked again.
- **Later it looks whether that was worth it.** It compares how long changes waited in the weeks before and after, as [the code host tells it](guardrails.md#look-report-offer). A change is worth it when it saves more waiting in four weeks than the time agents worked on it. In a private repository it is not worth it when machines now work at least a fifth longer for a change than before, because that can cost money. Then an agent looks at once for what brings it down again. When the last two were not worth it, the factory stops picking until changes wait one and a half times as long as after the last one.

`faster_checks` in `start.show` has all of this: whether it is on and otherwise why not, the last five picks with the minutes `before` and `after`, the same for the machines under `machine_minutes`, and what was left for a person. `not known` there means that the code host did not say. It does not mean that it cost nothing. Another cause can make checks slower or faster in the same weeks. So the numbers say whether to go on, and do not prove what one change did.

Set `"faster_checks":false` in `start.set` to go without it. A pick that nobody works on is then dropped.

## Let agents change the pipeline

Most of what makes slow checks faster is in the files that say how the project is built, checked and released. Whoever changes them can change what is checked and what gets which credentials. So GitHub does not let the factory's App change anything under `.github/workflows` without a right of its own, and the factory does not ask for it. An agent can prepare such a change, and a person has to bring it in.

You can allow it for a project. It is off until you do. It takes two steps, so that neither of the two alone opens it:

1. Add `pipeline` to the `actions` of [the connection](factory-github.md#choose-the-work), and accept the new right of the App on GitHub.
2. Set `"pipeline":true` in `start.set` and approve the preview. It needs an `agent` and `look`, and does not work with `"tickets":"ask"` or the level `regulated`.

- **Only for a ticket that names such files.** Its scope has to say `web/.github/workflows/ci.yml` or `web/.github/workflows/*`. A wider one, such as `web/*`, is not enough. All other changes are sent without this right.
- **Never without the look of another agent,** also when you approved the ticket yourself. It looks for the same things as in [any other change](#another-agent-looks-at-every-finished-change). When it finds a fault or cannot tell, the change does not go out. It goes by what the ticket asks for. In a trial it found a ticket fine that asked to run the security scan only at night. So whoever may write tickets for this project can also ask for that.
- **Somebody still has to send it.** A finished change of these files [waits like any other](#when-the-project-lives-in-a-repository-elsewhere). If somebody else's change arrives first, it goes on top of that and needs no other look, as long as the change itself stays the same.
- **Turning it off works at once.** `"pipeline":false` also stops a change that is already finished or has an open pull request. It is then sent or merged only by a person. When you turn `look` off, this goes off with it and does not come back by itself.

`pipeline` in `start.show` says whether it is on and otherwise why not. `closed` lists the files that the factory cannot send, and `right_missing` the repositories where only the right on GitHub is missing. A change that is held back for one of these reasons ends in `pipeline_closed`, and the answer names the reason.

Only GitHub has this special right. Where the factory publishes through a connection of another kind, that connection decides what it accepts.

## Ask and report on the ticket itself

People should not have to look anywhere else. Turn this on in `start.set`, with the names your tracker uses:

```json
{"tell": {"ask": true, "open": true, "working": "In Progress", "person": "Needs input", "done": "Done"}}
```

Leave out what you do not want. The tracker connection must be allowed to write issues: `issue`, or `issues` for a GitHub App. On GitHub the names are labels.

**Whoever can read a ticket can read what the factory writes there.** A question can mention files and details of the source, and a note can name the reason why work stopped. Where the tracker is open to more people than the source, such as public issues for private code, leave `ask` out. The questions then reach the project's chat only. The status tells nothing but where the work is.

- **A question** appears as one comment, with a recommended answer. Somebody on the team answers in a comment below it, in their own words. "As recommended" is enough. An answer in chat counts too.
- **Whose answer counts.** Only a person whom the tracker itself names as part of the team. On GitHub that is an owner, member or collaborator, in Linear a user of the workspace, in Jira an account that is not a customer or an app. These are the people whose tickets start by themselves. `authors` lets a tool open tickets, never answer. Names, bots and everything unclear do not count. On GitHub, somebody who hides their membership in the organization may count as outside. Add them to the repository. If anybody with an Atlassian account may comment in your Jira project, leave `ask` out.
- **Give the factory an account of its own.** With a GitHub App it has one. A token may belong to a person. Then the factory's own comments are told apart only by their mark, and anything else that posts with that token can answer as that person. The preview of `start.set` and `start.show` warn about every connection where this is possible.
- **What counts is their own words.** Quoted or copied lines of the question are left out. The answer is taken once. Changing or deleting the comment later changes nothing. If it settles nothing, the agent reads what was written since and asks again. An answer that seems to hold a password is not taken, and the ticket says so.
- **The status** shows that the ticket is being worked on, needs a person or is done. After an answer the ticket goes back to where it was.
- **Only questions from the agent that fills in tickets** are written on the ticket. A question for other people stays where it was asked, and the ticket only says that a decision is open. While `ask` is on, that agent does not see comments from outside the team, so that nobody there can steer what is asked.
- **When an agent gives up**, work stops without a result, its tries are used up, only the owner can start it, or a ticket seems to hold a password, the ticket says so once. A fault that can pass bothers nobody.
- **What was finished before** you turned this on is left alone.
- **A ticket on hold or closed stays there.** The factory looks again just before each move. What it has to say, it says after the hold.
- **The factory does not argue.** If somebody moves the ticket, it stays there until something new happens.
- **When work is cancelled**, the factory takes its own status or label back and says nothing.
- **Where the factory puts a ticket is nobody's yes.** With `chosen`, only a person's move to a `ready` status counts.
- **A comment is never sent twice.** If the tracker did not confirm one, the question still waits in the factory and in chat.

### Put the factory's own tickets on the list

Some tickets begin in the factory: an agent noticed a fault, an alert came in, or [an agent outside](outside-agents.md) asked for something. With `open` in `tell` each of them gets one issue: `true` for lists on GitHub, and for Linear and Jira as described below. From then on it is a ticket like any other: questions and their answers stand on it, it shows its status, and a `hold` status or closing it stops the work.

- **It starts by the same rules as before.** The issue approves nothing. It does not count as a stranger's either, although GitHub takes the factory's account for one. If your tracker puts every new issue in a `hold` status such as Backlog, that holds it back only once somebody has moved it there.
- **Only where not everybody can read it.** What an agent noticed may be a security hole. On GitHub the factory looks by itself, before each issue: the repository must be private. An internal one, which a whole company can read, does not count. Otherwise `start.show` says `list_not_private`, and the ticket stays in the factory.
- **Linear and Jira do not say who can read a list**, so the owner says it, for each list by its ID: `"open": {"private_lists": ["team-list"]}`. Without that `start.set` refuses `open`. The preview repeats what the owner says with this yes, and the journal keeps it. A list that is connected later is not covered: `start.show` then warns with `list_not_named`, and no issue is opened there. If more people can read a list than may know of a security hole, leave `open` out.
- **Which list.** What an agent noticed during a ticket goes on that ticket's list, everything else on the project's first one.
- **One ticket is one issue.** It carries a mark, and the next read of the list connects the two by it. If the tracker did not confirm it, it is not sent again. Is it still missing after 15 minutes, `start.show` says `issue_not_seen`. Then look for it on the list. If it is not there, open one yourself and cancel the ticket.
- **A changed text counts**, as with every ticket. What is not changed is not read again.
- **When it is done**, the factory closes the issue on GitHub. In Linear and Jira the `done` status does that.

`start.show` lists under `on_the_tickets` how many tickets wait for an answer and what did not work, for example `unknown_status`. `null` turns it off.

## When an agent notices something else

An agent never widens its own ticket. While tickets start by themselves, it may end its work with a short list of faults it saw elsewhere. Each becomes a ticket of its own and follows the same rules as any other. An agent fills in what is missing if you allow that. Then the ticket starts as soon as there is room.

- **At most three for each ticket**, however often it is tried. Only faults that would do harm, no wishes and no matters of taste.
- **Nothing twice.** A fault with the same title as a ticket that is open, or that somebody cancelled, opens nothing. If it was fixed, or closed as done in the tracker, and is back, it does. A ticket that somebody closed there as "canceled", "not planned" or "won't do" is a no.
- **A chain ends.** After `chain` tickets that came out of one another, the next one waits for the owner and says `start_chain`.
- **It is not part of the first ticket.** It has its own budget and its own release note. `explain` shows where it was noticed under `noticed_in`.
- **What came out of a stranger's ticket waits.** Somebody said yes to that ticket, not to what its text may lead an agent to.
- **A key is not repeated.** A key or password in the source is worth a ticket. The ticket says where it is and leaves the value out.
- **A bad list changes nothing** about the work it came with. What was wrong is in an event of kind `notice_ignored`.

These tickets are in the factory only, until you let it [put them on your issue list](#put-the-factorys-own-tickets-on-the-list).

## See how much it asks of people

`people` in `start.show` counts the last 30 days:

| Field | Meaning |
| --- | --- |
| `finished` | Tickets that were completed |
| `by_themselves` | Those that needed nobody from beginning to end |
| `somebody_had_to` | `questions` answered, `approvals` given to one ticket, and `restarts` of work that had stopped |
| `open_questions` | Questions that wait for an answer now |
| `hours_to_an_answer` | How long people took, in the middle and at most |

An answer counts as a person's unless it says that an agent gave it. Opening a ticket counts as nothing, and neither does what the factory fills in by itself. A change to a ticket that had not stopped is not counted either: the factory cannot tell whether it was needed.

When few tickets finish by themselves, `now` says what the open ones wait for. A question that keeps coming back is a rule that nobody has written down. Answered once as a [decision](intent.md), it holds for every later ticket that names the rule.

## Turn it off

Set `"tickets":"ask"`. Waiting tickets stay where they are. Work that relied on the standing yes is not delivered. It stops when its current step ends, and goes on by itself when the setting comes back. Finished steps are kept. If an agent was in the middle of writing, that step is done again. Such a stop does not count as a failed try. The same happens when a ticket gets a `hold` status and later leaves it.

When the owner changes who may start (`tickets`, `ready` or `authors`), work that has begun is checked again as if it were new. If it no longer fits, it stops in the same way. `start.show` and `status` then list it under `stopped`, with what was allowed before and what is allowed now. Limits for one ticket are checked again every time.

## Before you go back to an older version

Versions up to 1.40.70 do not know the check `lacks`, which says that a text has to be gone. Agents use it often when they get a ticket ready. There, such a ticket fails even when the work is right. It goes to `repair` with `acceptance_mismatch`, and each run uses up one of its tries, until `explain` says `attempt_limit`. Nothing wrong lands. Nobody can change the ticket there either, not even its priority, unless the same `ticket.revise` replaces that check. Otherwise it is refused with `invalid_verification`.

1. **Before you go back,** find the open tickets with `"lacks"` in their `verification` in `millwright list --kind ticket`, and put each on hold with `ticket.hold`. If you have gone back already, do it there. It works in both versions.
2. **After the next update,** lift each hold with `ticket.hold`. The ticket goes on, and a held one has lost no try.
3. **If its tries are used up,** allow more with `ticket.revise` and a higher `max_attempts`.

If a ticket cannot wait that long, replace its check in the older version with `contains` and the new text.

## For maintainers

One record of kind `ticket_start` for each project, with `tickets`, `limits`, `ready`, `hold`, `authors`, `since` and `routes` (when each tracker was first read). With an agent it also has `agent`. No record means `ask`. What an agent did with a ticket is in a record of kind `ticket_fill`, what others found in its changes in one of kind `second_look`, and what the factory said on it in one of kind `ticket_voice`. An issue that the factory opens has a record of kind `ticket_issue` under its mark, and its ticket then has `own_issue`. `seen.free` names the `hold` status in which such an issue began, as long as nobody has moved it there. A ticket never gets `authorized` from this setting. The answer is worked out at admission and while the work runs. The attempt keeps `start`, with the revision of the setting it relied on.

An older version ignores the record. After a rollback every ticket needs its own approval again. The older version suspends running work that relied on the setting and does not deliver it. `explain` and `status` then say `authorization`. After the next update the setting counts again, and that work goes on by itself unless something had already landed or something else is in the way.

An issue that the factory opened stays connected to its ticket after a rollback, as long as the list was read once since. One that was opened in the last minutes before it, and not read yet, arrives there as a second ticket, and both may start. Cancel one of the two. An issue that began in a `hold` status waits in an older version, and afterwards too, until somebody moves it. An older version does not know `open` in `tell`: name `tell` without it when you change the setting there.

An older version does not look at finished changes. A look that runs during the switch is withdrawn there, and its change goes on without it. `look` is forgotten when the setting is changed there. After the next update it is on again until you set it anew. `faster_checks` and `pipeline` are forgotten in the same way, but then they stay off until you approve `start.set` again.

What the factory picked to make checks faster is in a record of kind `faster_checks`, and its ticket has `keeps_checks`. An older version picks nothing and finishes what was picked before. It does not insist on a look at it. After the next update the factory goes on from its record.

An older version reads no status in the tracker, so a `hold` status is also kept on the ticket itself, as `"hold":"tracker"`. After a rollback:

- A ticket that had a `hold` status at the last read stays back, also one with its own approval. `explain` then says `held`. Work that is running on it is suspended. If the ticket has its own approval, that work does not go on by itself later: approve the ticket again with `ticket.revise`.
- A ticket that gets a `hold` status only then is not held back. Use `ticket.hold` for it.
- A ticket that leaves its `hold` status only then stays back until somebody lifts it with `ticket.hold`, or until the next update.

After the next update the status counts again. What was read before the rollback still counts for an issue that has not changed since. For a changed issue the older version has dropped it. If there are `hold` names, that ticket starts only after the next read. A hold that the owner set with `ticket.hold` is never changed by any of this. In this version `ticket.hold` with `false` lifts only the owner's own hold. If the status holds the ticket back too, or is not known yet, the answer says `"hold":"tracker"`.

Projects with [delivery lanes](delivery-lanes.md) cannot use it. Their tickets need an approval for the exact branch.
