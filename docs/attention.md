# Choosing what goes into an assignment

A worker should see the applicable decision even if the search term never appears in it. Millwright attaches the mandate, effective decisions, revision pins, work, scope and limits separately. Verification still runs independently. Keep required outcomes in acceptance cases, governing decisions in scoped intent and rare regressions in executable tests. A lesson is optional advice.

## Find evidence

`ontology search` ranks eligible facts, paragraphs from the project's documents and excerpts from its code before applying the result limit. Ticket context takes six of each. Exact phrases and direct word coverage come first. Equally relevant decisions take priority over other facts. A directly matching glossary term can expand the search once within its scope. Changing storage order alone cannot promote a result. A scope filter applies to facts and alias expansion. Indexed repository excerpts remain project-wide. Search results cannot authorize work.

Words such as "the", "is" or "where" count only when a question has no others. So a question about something that nobody wrote down finds nothing. When a paragraph has only some of the words, `missing` lists the others: "What are the hours for canoe rentals?" finds "The greenhouse opens at sunrise" below the heading "Hours", with `canoe` and `rentals` missing. Such a paragraph is close to the question and often no answer to it.

A name in capitals counts even when the same small word does not: US, IT, WHO, CAN. It finds only the same capitals, so "Expand US delivery" does not find "tell us". A question all in capitals has no such names. Other names that are also such words do not count, for example the month May in "Schedule May reminders". Search for the word alone, `May`, or for the other words of the rule. Decisions that are linked to a ticket arrive anyway.

Search compares words. It does not know that "helpers" are "volunteers", and a question in Japanese does not find an English rule. Languages that write without spaces are found only by the same run of characters. When a search finds nothing, ask again in the words that the project may have used. Finding nothing does not prove that there is no rule.

`documents` holds whole paragraphs, list items and table rows from Markdown, reStructuredText and AsciiDoc files anywhere in the project, with the headings above them. They are ranked by themselves, so many lines of code cannot push out one sentence. A rare word counts more than a common one. Blocks of commands are found too.

The index keeps likely credentials out. Where a section of a document names a password, token or key, or a file of code or settings does within a few lines, only ordinary words are stored. Ordinary are common English words, short words and numbers, and words that the project uses in at least five places where no credential is near. A place is a heading, a list item, a table row, a paragraph (a very long one counts once per thousand characters) or a file of code. A word that is neither of these is never stored there, whatever the sentence says about it. "Never record a password on paper" stays whole, and "Keep the password behind the trellis" loses its last word. The reader then looks in the file. Everyday things and people, seasons and weekdays may be a password themselves. They stay only as a place, a time or the people a rule is about: "in the drawer", "every Monday", "never give it to visitors". So "the token window is an hour" loses "window", unless the project speaks of windows in five other places. Every other word becomes `[…]`: "The password for the desk is […]". Right after "password:" or "password is", more is hidden, also well-known passwords such as "admin". A rule such as "Passwords mustn't be written to the log" stays whole. Where more than a third of a paragraph, list item or table row would be missing, only the name is left, for example `password`. `withheld` on the result says to read the rest in the file, and the reply of `ontology index` counts these places.

This has limits. A value can get through when nothing near it names a credential, when the name only stands in the introduction of a page and the value in a longer sentence further down, when it is an ordinary word that says little by itself ("required", "daily"), or when it also stands in five places without such a name. In a small project that is not in English, more is hidden than necessary. Passwords do not belong in a repository.

Two cases are known and stay visible:

- An everyday word right after a word for a place or a time ("behind window", "until October"), after "for" or "of" and the name ("the password for window"), or right before the name ("the window password").
- A word that the project itself uses in five places or more where no credential is near. It is hidden only right after "is", a colon or an equals sign. In "use swordfish as the password", "password swordfish" or "changed to swordfish" it is shown. So never take a word of the project as a password: no product, code name or place.

An index that an older version made has no paragraphs. The factory builds it again once by itself, when no work waits.

## Compare before limiting

The default is `{"mode":"shadow","bytes":8192}` under the project's `policy.guidance`. All active lessons for the routed profile and applicable project and area still go to the local launch in their existing order. Millwright computes a bounded alternative on the same inputs. Inspect it on real tasks before opting in.

For example, create a disposable project with a limit on optional advice.

```sh
millwright project.create '{"id":"calendar","policy":{"guidance":{"mode":"bounded","bytes":8192}}}'
```

For an existing project, read the project record and merge the setting into its policy. Submit the **complete** policy and current revision as `expected` to the owner operation `project.policy`. Restore shadow mode the same way. Changing the policy can invalidate active work. Use an idle project.

In bounded mode, Millwright ranks lessons by the ticket title as a phrase, shared words with the title and acceptance criteria, area specificity and stable lesson ID. It searches both the case and instruction. It skips a lesson if the whole instruction would exceed the remaining space, then tries the next one. A skipped lesson stays active. No acknowledgment, popularity or age affects selection.

The limit is 2 to 65,536 bytes of the canonical JSON guidance array, including quotes, escapes, brackets and commas. Two bytes allow only `[]`. It does not cap the entire prompt or estimate provider tokens. Launch still scores the eligible set. An index separates unrelated projects, profiles and areas. The first selection builds it on older installations.

## Inspect a specific launch

```sh
millwright guidance audit --project calendar
millwright guidance.selection '{"project":"calendar","attempt":"ATTEMPT_ID","offset":0}'
```

The same read-only MCP tools are `guidance_audit` and `guidance_selection`. The adapter supplies the project. Pass an attempt ID and integer offset to the latter. Follow `next` until it is null. Pages contain up to 100 ranked IDs and lesson revisions. Inspect `proposed` for the bounded choice and `included` for the actual assignment. Check `launched` separately. An interrupted launch can have a plan without a confirmed return.

The attempt stores aggregate counts and sizes, selector version, digest of the proposed ID and revision pairs, and the event sequence through which lessons were considered. Inspection reconstructs that historical set on demand and checks it against the recorded plan. Later edits cannot alter the original comparison. This requires the original history and context. Older attempts without this evidence report `selection_unavailable`.

`observed.selection` in the audit separates hypothetical savings in shadow mode from actual omissions in bounded mode. Counters cover completed launches with selection records. Non-offline workers returning successfully generate receipts for included IDs. Matching a reported instruction hash only indicates acknowledgment. Identical instructions have identical hashes. The offline patch runner does not report usage. Enrolled source transfers retain their separate brief. Independent trials still control their own inputs.

Compare verified outcomes, missed edge cases, repairs, latency and total cost with equivalent authority, models, effort and budgets. Include tasks where useful advice goes unacknowledged. [Protected comparisons](maintenance.md) can reveal regressions that a smaller prompt alone cannot.
