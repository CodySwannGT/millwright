# Could a newcomer run this project?

Find out by letting one try. Intake gives sessions that have never seen a project real work the team already finished, compares the results and writes down whatever they were missing. It works for a project you are bringing in and for one that has grown since it started.

Adoption alone does not do this. It takes an inventory and builds a search index. It does not learn what the product is for, what its words mean or what must never happen.

```sh
millwright intake.status '{"project":"portal"}'
```

`state` says where things stand. `next` says what to do and whether an agent or a person has to do it.

## One round

Every session gets one folder and writes one `report.json` in it. The factory writes the folders and reads the reports.

| Step | Who | Get a folder | Send the report |
| --- | --- | --- | --- |
| Choose finished work | An agent that will not take a round | | `intake.tasks` |
| Try it | A new session | `intake.begin` | `intake.attempt` |
| Compare | A different session | `intake.compare` | `intake.grade` |
| Repair | The session that tried | `intake.repair` | `intake.finish` |
| Answer | A person | `intake.sheet` | `intake.answer` |

Then start again with another new session. `next` names the step you are on.

**Choose finished work.** Pick changes already on the project's branch. Write each `ask` the way someone first asked for it, without hinting at the rules it turned out to depend on. Good choices are changes where a sensible newcomer could go wrong. Start with at least eight. A round uses two, and no task is used twice, because a repeated task only shows that the last mistake was fixed.

```sh
millwright intake.tasks '{"project":"portal","session":"operator","tasks":[{"id":"late-fee","repo":"app","done":"FULL_COMMIT","ask":"Charge for late cancellations."}]}'
```

`intake.past` shows where the project's tickets and pull requests are, and which finished changes name one. A finished ticket has the words somebody first asked in, so look there first.

Running a project is more than changing it. Also choose work that left no change: a release, an alert somebody looked into, the monthly job, a question from support. Say which version the project was at, and what the team really did and how it turned out:

```sh
millwright intake.tasks '{"project":"portal","session":"operator","expected":1,"tasks":[{"id":"november-invoices","repo":"app","at":"FULL_COMMIT","ask":"Send the invoices for November.","did":"We ran the export, compared the total with the bank and then sent them."}]}'
```

The session works that out on paper. It reaches no real service. Leave customers' names and details out of `did`.

To add more later, pass `expected` with `tasks.rev` from `intake.status`. If a task gives its answer away, remove it with `"drop":["late-fee"]` before anyone tries it. The same work never counts twice, whether it arrives as a commit or as the merge that brought it in.

**Try it.** The folder holds the instructions, one task, the project as it was before that change, the pages written so far and what people have said. Pages about other repositories are in `pages/`, as they were before the work began. If people changed a page as part of that same work, the session gets the earlier page. A draft that the repository disagrees with is left out, so nobody is tested on a page people turned down. It leaves out history, links and private files. A Git name outside UTF-8 stays out of the packet on every platform. The README counts omissions and lists up to 20, showing such names in hexadecimal. Put it outside any Git checkout. Start a new session and give it only that folder.

```sh
millwright intake.begin '{"project":"portal","session":"round-1","output":"/private/work/1"}'
millwright intake.attempt '{"round":"ROUND","expected":1,"report":"/private/work/1/report.json"}'
```

Use the round's `id` as `round` and its latest `rev` as `expected`. While `tasks_left` is above zero, call `intake.begin` again with the same session and a new `output`, and give that session the new folder. Tasks come one at a time, oldest first, because a later version of the project already contains the earlier answer. Work that left no change comes last. The same call replaces a lost folder. If the session dies, close the round with `intake.finish` and `abandoned`. Its tasks stay available if nothing was reported. If work was reported and never graded, the count of clean rounds starts again.

**Compare.** Give the grader's folder to a session that has not taken a round here. It shows each attempt beside the finished work. A different solution is fine. A wrong guess is something untrue about the product or project that the work relied on.

```sh
millwright intake.compare '{"round":"ROUND","output":"/private/work/2"}'
millwright intake.grade '{"round":"ROUND","expected":3,"session":"grader-1","report":"/private/work/2/report.json"}'
```

**Repair.** Give this folder to the session that tried. It holds the grade, the pages and the answers, and says where the full project is. The session may also read any docs, tickets, pull requests and logs it is authorized to see. `past.json` lists the finished changes that name a ticket or a pull request: those of the tried tasks first, up to 20 for a merge, then the newest. It finds the usual forms, such as `#12`, `!34`, `APP-7`, `PR 1234` and links, and misses others. A title that seems to hold a credential is left out. The factory only points there. The session reads with the tools that whoever runs it has approved. It reports pages to write, change or remove, and questions only a person can answer. Every page cites a source: a line, a commit, a link, an answer, or a ticket, review or message named in words (`said`). Pages are Markdown and stay in the factory as drafts.

The report also says which places it read (`read`) and which it could not (`not_read`, with the reason). `past` in `intake.status` shows both. The first session that repairs also asks a person, once, where else people write about the project: a chat channel, meeting notes, support requests, contracts.

A question can ask for more than a fact. Its `kind` says so:

- `access`: the session could not read or try something. It names the work that failed and the least access that would do.
- `tool`: the work needs something that nobody has set up.

A person answers these on the same sheet, which says what a yes leads to. Then `next` says `arrange`: read the answers and set up what they allowed and nothing more, before the next round. Once `state` is `ready`, this waits until another round is due. An answer grants nothing by itself. `by` says who gave it. An agent never acts on an answer of this kind that it entered itself. The answer stays what the person was asked for: asking again cannot turn it from a fact into a permission. A question that now asks for something else needs its own `id`, and `set_aside` says so with `needs_its_own_id`.

Reports are read as they are. Extra fields are dropped and listed in `ignored`. Questions the session may not ask or close are listed in `set_aside` with the reason, and the rest of the report is kept.

**Answer.** Export the open questions, most important first, and give the file to whoever knows. Do this before the next round.

```sh
millwright intake.sheet '{"project":"portal","output":"/private/work/questions.csv"}'
millwright intake.answer '{"project":"portal","file":"/private/work/questions.csv"}'
```

It opens in any spreadsheet program. Save it as CSV UTF-8. Each row has a best guess, so "yes" is often enough. "Nobody knows" is a real answer. It stays visible and stops blocking. "I don't know", "ask Dana" and "nobody but Dana knows" are not, because someone can still be asked. If asking somebody is the rule itself, write it as a sentence: "Staff should ask billing."

People decide what matters:

- Change "How much it matters" to `high`, `medium` or `low`, with or without an answer. No session can change that rating or close the question.
- A session cannot lower an important question by itself. It can withdraw one nobody rated by citing a line, commit or answer that settles it.
- After a person has replied, a session may ask again with a reason. That holds nothing up unless a person rates it `high`. The earlier answer stays in use meanwhile, and the sheet shows it. A new answer keeps the old one on record.
- A second person cannot replace the first person's answer or rating by accident. When you know which one is right, send it through `answers` with `"replace":true`.

Rows that were not recorded are listed in `skipped` with the reason. The factory recognizes only common ways of not answering, so it also returns the replies to important questions in `important`. Read them. If one does not answer the question, find out and send the real answer with `"replace":true`. You can also send `answers` directly. Record only what a person said. Never answer for them.

## When it is finished

`state` is `ready` when all of these are true:

- The last two graded rounds were clean: every task done, no wrong guess.
- No important question is open, and a new session has seen every important answer.
- Nothing the pages rely on has changed since, and no draft conflicts with the repository.

What a session says about its own readiness is recorded as `claimed_ready` and never counted. One wrong guess starts the count again, even in a round that is then abandoned.

`untested_pages` are pages the last session wrote, or that were settled since it began. No other session has worked from them yet.

When the project [takes in another repository](operator.md#add-a-repository-to-a-project-that-is-already-here), earlier rounds say nothing about it. A project that was `ready` becomes `recheck`, and the count of clean rounds starts again. `untested_repositories` names it until a session was graded on work in it. Choose tasks from there.

## Get it into the repository

```sh
millwright intake.propose '{"project":"portal","output":"/private/work/pages"}'
```

This writes the drafts to a folder and lists pages to remove. It does not edit a repository, open a pull request or authorize anything. Put them on a branch and use the project's usual review. Reviewers may change a page before it lands. After that, the repository's version is the one that counts, and a page people removed stays removed.

The factory does not guess what a different version means. When the repository holds text that intake never wrote, the page is a `conflict`: it is left out of the proposal and `next` says `reconcile`. Compare the two. If the repository's version is right, for example because a reviewer reworded it, say so:

```sh
millwright intake.settle '{"project":"portal","files":["app/docs/fees.md"],"why":"Reworded in review"}'
```

Otherwise leave it. The next repair folder holds both versions, and that session keeps what is true from each.

If something the page cites has changed too, the call is refused with `source_changed`. Check that the repository's version is still true, then send `"checked":true`. `intake.status` keeps the reason you gave.

## Keep it true

- **A source changed.** When a cited line or answer changes, or its repository cannot be read, `next` asks someone to `correct` that page. This still applies after people edit the page, unless they edited it with or after that change.
- **Work finished.** Once intake has started, workers are reminded to check whether their change or its review makes a page untrue or settles something the code cannot show. That goes where the next person will look: a page, a comment beside the code or a decision. A remark that keeps coming back should become a check. `next` lists finished tickets that touched no page. Record the outcome with `intake.note` as `updated` or `nothing`.
- **Time passed.** After 180 days `next` asks for another round. A round after a large change is worth more than a date.

A new project starts with nothing written, on purpose. Pages filled in on day one mostly repeat the code. Record decisions as they are made, and start rounds once there is finished work to try.

## What belongs on a page

What the code cannot say: what the product is for, what its words mean, what must never happen and why, how recurring jobs are done, how to check work and who to ask. Put the other names of a word next to it: "**Guardian**, also called surety: the person who signs for a minor." Search then finds the page by either name. Put each thing where someone doing that work would look. An instruction file, a skill, a folder note and a glossary are all places an answer can live. None is required. Say where credentials are kept, never what they are. Common credential shapes are refused, but only a person can catch the rest.

## What this does and does not prove

- A clean round covers the kind of work it tried. Choose varied work.
- The factory does not start the sessions. An operator does, with whatever agent and spending they have already approved. It cannot tell whether a session name is honest or whether a session looked outside its folder.
- Tickets and pull requests are sources, not places to keep knowledge. They show what somebody wanted or said on one day, and in a public repository anybody can write one. A session checks them against the code and asks when the two disagree. They never become work or a decision by themselves.
- Whoever repairs the pages reads the finished project, so a page can describe the very work a later task asks for. `new_work` on each round counts tasks finished after the last pages were written. The pages could not have described those, unless the work was squashed from a branch that was already there to read. The factory picks them first, so keep adding recent work.
- Answers show up in the project's search and in the next folder. They are what someone said on a date. Only an [active decision](intent.md) governs work.

The [guardrail report](guardrails.md) has a `context` area for the wider question. Two clean rounds count there as evidence that a newcomer was seen working.
