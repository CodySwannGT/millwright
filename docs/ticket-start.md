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

**Tickets that were there before do not start by surprise.** They wait, also when a tracker is connected later. To take them along, connect the tracker, let it be read once, and preview with `"waiting":"include"`. The approval covers exactly the tickets that the preview listed. A closed issue is not on that list.

**A closed issue that is opened again counts as a new ticket**, when the factory saw it closed after you made the setting, or after your last `include`. If it cannot tell, for example because the issue was opened again before the next read, the issue waits. Opening it again chooses nothing: with `chosen` it still needs a `ready` status, and a stranger's issue still waits for the team. An issue that the factory reads for the first time after your word counts as new, even if it was opened shortly before.

When you go from `chosen` to `everything`, what nobody chose until then waits too.

## Who works on it

Nobody has to name an agent. A ticket that names none goes to one of the [enrolled agents](control.md#coding-profiles) that may work on this project. The factory picks among them at each start, by the usual rules for cost, quota and routing. `start.show` and the preview list them under `agents`.

- An agent counts when it is enrolled, authorized, not expired, may do `implementation`, and is not limited to other projects. If the project's policy lists `profiles`, only those count.
- An agent that costs money for each run counts only when the ticket's own budget covers it.
- If one has used up its quota, the next one takes over. If all have, the tickets [wait and go on by themselves](#when-an-agent-reaches-its-limit).
- If there is none, the ticket waits with `no_agent`. It goes on by itself as soon as there is one. A [worker on another machine](control.md) that the project's policy lists under `workers` can take it in the meantime. If the project has an agent, such a worker is refused this ticket.
- A `profile` or `profiles` on the ticket decides instead. So does a change that the ticket brings along in `edits`. A ticket that the owner approved on its own is given to nobody by this rule.

## When an agent reaches its limit

A subscription limit, such as the one for five hours or for a week, resets by itself. Nobody has to do anything about it.

- The agent rests for 10 minutes. After that, one ticket tries it. If the limit still holds, the next rest is twice as long, at most an hour. When the agent works again, the others follow.
- Meanwhile a ticket goes to another agent that may do it. If there is none, it waits with `agent_limit`. Its draft is kept, and the start does not count as an attempt. `explain` shows in `waits_until` when the agent is tried again. `status` lists the agents that rest under `agents_at_limit`.
- Work that already runs with this agent goes on.
- When you change the agent, for example with another sign-in, it is tried at once.
- After 8 days the reason is `agent_stuck`. No limit lasts that long, so somebody should look at the agent. It is still tried every hour.
- Two cases still wait for a person with the state `suspended`: the draft could not be saved, or it was advice that somebody asked for.

## Limits

| Name | Default | Meaning |
| --- | --- | --- |
| `ticket_seconds` | 3600 | The most work one ticket may ask for |
| `ticket_cash` | 0 | The most money one ticket may ask for |
| `day_tickets` | 20 | Tickets started in any 24 hours |
| `day_seconds` | 28800 | Work in any 24 hours, with the time reserved for running work. Work that began earlier counts with the part that falls into them. Time in which a ticket [waits for others](execution.md#several-tickets-at-once) is no work and does not count |
| `day_cash` | 0 | Money in any 24 hours, counted in full while any part of the work falls into them |
| `chain` | 3 | How many tickets may come out of one another |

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

If the project maps an alert to one known outcome (`review.signals` in its policy, see [ticket refinement](ticket-refinement.md)), the factory fills in that outcome, its check and its paths, and starts. An alert without such a mapping waits for somebody to say what fixing it means.

## Turn it off

Set `"tickets":"ask"`. Waiting tickets stay where they are. Work that relied on the standing yes is not delivered. It stops when its current step ends, and goes on by itself when the setting comes back. Finished steps are kept. If an agent was in the middle of writing, that step is done again. Such a stop does not count as a failed try. The same happens when a ticket gets a `hold` status and later leaves it.

When the owner changes who may start (`tickets`, `ready` or `authors`), work that has begun is checked again as if it were new. If it no longer fits, it stops in the same way. `start.show` and `status` then list it under `stopped`, with what was allowed before and what is allowed now. Limits for one ticket are checked again every time.

## For maintainers

One record of kind `ticket_start` for each project, with `tickets`, `limits`, `ready`, `hold`, `authors`, `since` and `routes` (when each tracker was first read). No record means `ask`. A ticket never gets `authorized` from this setting. The answer is worked out at admission and while the work runs. The attempt keeps `start`, with the revision of the setting it relied on.

An older version ignores the record. After a rollback every ticket needs its own approval again. The older version suspends running work that relied on the setting and does not deliver it. `explain` and `status` then say `authorization`. After the next update the setting counts again, and that work goes on by itself unless something had already landed or something else is in the way.

An older version reads no status in the tracker, so a `hold` status is also kept on the ticket itself, as `"hold":"tracker"`. After a rollback:

- A ticket that had a `hold` status at the last read stays back, also one with its own approval. `explain` then says `held`. Work that is running on it is suspended. If the ticket has its own approval, that work does not go on by itself later: approve the ticket again with `ticket.revise`.
- A ticket that gets a `hold` status only then is not held back. Use `ticket.hold` for it.
- A ticket that leaves its `hold` status only then stays back until somebody lifts it with `ticket.hold`, or until the next update.

After the next update the status counts again. What was read before the rollback still counts for an issue that has not changed since. For a changed issue the older version has dropped it. If there are `hold` names, that ticket starts only after the next read. A hold that the owner set with `ticket.hold` is never changed by any of this. In this version `ticket.hold` with `false` lifts only the owner's own hold. If the status holds the ticket back too, or is not known yet, the answer says `"hold":"tracker"`.

Projects with [delivery lanes](delivery-lanes.md) cannot use it. Their tickets need an approval for the exact branch.
