# Work in an ordinary checkout

Start your usual coding agent from the repository root. Ask it to use the Millwright skill to find a convention, investigate a failure or verify a change. Millwright and new projects created with `project.create` carry their own instructions and skill in Git. Once committed, these work without a Millwright binary, controller, account, daemon or wrapper. Each agent still has its own authentication and trust requirements.

| Agent | Project instructions | Skill location |
| --- | --- | --- |
| [Codex](https://developers.openai.com/codex/skills/) | AGENTS.md or an existing AGENTS.override.md | .agents/skills/millwright/SKILL.md |
| [Claude Code](https://code.claude.com/docs/en/skills) | CLAUDE.md importing AGENTS.md | .claude/skills/millwright/SKILL.md |
| [Antigravity CLI](https://antigravity.google/docs/skills/) | [AGENTS.md](https://antigravity.google/docs/rules/) | .agents/skills/millwright/SKILL.md |

Both skill copies come from [one source](../skills/millwright/SKILL.md). A host may disable project guidance or prefer a more specific rule. Check the skill's location in that client. No startup commands, model calls, global plugins, hooks or automatic connections are installed.

## Add to an existing project

Adoption and refresh only inspect a project. An authorized maintainer can install the same integration separately in a local Git checkout. Use a trusted installation from the project root, or give every command the same `--root PATH`. The checkout commands run locally even when a service is available. They accept neither remote administration nor worker RPC.

```sh
millwright embed status
millwright embed plan --pretty
```

Review the proposed paths and content. Set `plan_id` to the returned `result.expected` value. A changed input needs a new preview.

```sh
millwright embed apply --expected "$plan_id"
millwright embed status
git status --short --untracked-files=all
```

Check the diff and include the intended files in your normal review and commit, including `.agents/millwright.json`. Check ignore rules if any files are missing. The installer does not stage, commit or push. It preserves existing instructions around marked additions and reuses a standalone import of AGENTS.md. It honors a preexisting .claude/CLAUDE.md. The receipt records generated paths and hashes. Review it like any other project change. It provides change detection, not proof of authorship.

Run the same preview and apply after upgrading. If a managed file or block was customized, resolve the conflict before retrying. Keep durable local additions outside a managed block or in project documentation. For a generated whole file, move your changes to a separate project file and restore the reviewed original before updating. A different skill already named millwright requires explicit resolution. The installer refuses links and ambiguous ownership. For removal use `millwright embed plan --remove` and `millwright embed apply --remove --expected "$plan_id"` with the new plan ID. Review and commit the result. An interrupted multi-file operation can require restoring the affected paths from Git. Retain unrelated work.

## Share knowledge selectively

Keep normal documentation in place. A lesson useful across sessions can live in a short reviewed file such as [this example](millwright/local-verification.md). Describe the observation, when it applies and how to check it. Leave out private data and replace stale advice. No private controller data is copied into the project.

```sh
git grep -in -F -e 'native skill' -- '*.md'
millwright embed context --query 'native skill'
```

The optional second command cites paths, line numbers and a pinned HEAD revision. It reads committed instructions, docs, skills, task definitions and manifests through Git without running repository code. It considers at most 48 files and 256 KiB of content, omits files above 64 KiB, and returns at most ten excerpts. Tree listings above 1 MiB fail explicitly. Check skipped counts and truncation, inspect working changes separately, and keep retrieved content within its intended audience. Filtering cannot guarantee removal of sensitive content.

After adoption or `project.refresh`, Markdown in `docs/millwright/` also appears in the project's searchable evidence. The [guidance audit](agent-first.md) reports integration state per pinned repository. A trusted operator may separately connect [read-only MCP tools](agent-first.md) for current intent, readiness and quality. The local skill needs none of these services. Local edits and observations confer no authority to claim tickets, widen access or release software.
