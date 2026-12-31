# Operate a factory from Codex or Claude Code

Use a trusted Millwright installation on the operator's workstation. The operator CLI, personal skill and optional MCP server work without a local controller, `MW_HOME`, project checkout or ticket. Keep operator privileges outside project workers. The repository skill named `millwright` covers ordinary project work.

## Install a personal skill

Preview both destinations with `millwright factory agent`. Choose the client you use.

```sh
millwright factory agent --install --client codex
millwright factory agent --install --client claude
```

Each command installs one Markdown file in the current user's personal skills directory. [Codex](https://developers.openai.com/codex/skills/) uses `~/.agents/skills/millwright-operator/SKILL.md`. [Claude Code](https://code.claude.com/docs/en/skills) uses `~/.claude/skills/millwright-operator/SKILL.md`. Start a new session to discover it. No client settings, MCP registrations or cloud resources are changed.

A second installation leaves identical bytes alone. A different file, unsafe link or directory writable by another user stops installation. Compare the file with the trusted release before moving a conflicting copy aside. To remove the skill, remove only that installed file after checking for local edits.

Try this request in a new session.

> Use millwright-operator. Plan a factory named forge. Show me what access, infrastructure and monthly cost it would require. Stay offline for now and stop before deployment.

The agent can run `millwright factory example ssh` or `millwright factory example aws` to help prepare private configuration. Save only the response's `result` object as `forge.json`. Use a private working directory outside project repositories. The factory name is a CLI argument. Set `slots`, `agents` (for example `["claude","codex"]`), `routes` and `projects` to the intended scope.

For AWS, fill in the template's flat fields. Check `profile`, `account`, `region`, `subnet`, `vpc`, `az`, `instanceType`, `ami`, `bucket` and `storageGiB`. For optional access settings use only a public key in `sshKey`, a parameter name in `tailscaleParameter`, and the intended boolean for `rex`. Credentials belong in the operator's credential provider. With permission to query the account, `millwright factory discover --region REGION --profile PROFILE --account TARGET_ACCOUNT_ID` can help identify candidates.

If AWS placement is unresolved, see [choosing a target](operator.md#choose-an-aws-target-when-placement-is-open). Use only authorized discovery scopes. Organization inventory can require a different profile from the deployment target.

When authorized, register the local configuration with `millwright factory init forge --config ./forge.json`. AWS planning needs local dependencies and a verified release. If those are missing, the agent should report the prerequisite. `millwright factory prepare forge` may download them. Live inspection with `millwright factory inspect forge` requires authority to query that target. Use `millwright factory plan forge` for an offline proposal.

Review the complete plan locally with `millwright factory show forge`, including pricing assumptions, target, permissions and limits. Only after the human operator approves that exact plan may an authorized operator run `millwright factory deploy forge --approve PLAN_SHA256`. A digest identifies a plan. Possessing it grants no authority. Changing a client checkout requires its own explicit authorization and adoption preview.

## Optional read-only MCP server

Use a trusted personal session. Choose an existing factory name from `millwright factory list`. Preview the registration commands for that name.

```sh
millwright factory agent --name forge
```

The JSON result includes `mcp.command` and `mcp.args` for a stdio server. The two `mcp.register` arrays contain ready-to-review argument vectors for the corresponding client. A preview without a name has an invalid `<name>` placeholder to prevent accidental startup. Use the absolute executable path from the preview in place of the example below. Run only the registration appropriate to your client, with permission to change its settings.

```sh
codex mcp add millwright-forge -- /trusted/bin/millwright factory mcp --name forge
claude mcp add --scope user millwright-forge -- /trusted/bin/millwright factory mcp --name forge
```

Confirm the client runs as the same operator and uses the same operator directory as the CLI. It defaults to `~/.millwright-operator` and can be selected with `MW_OPERATOR_HOME`. Recheck the executable path after updates. User-level registration may expose these tools in other sessions. Restrict access to trusted sessions.

Try asking “What does forge need before it can work autonomously? Use cached evidence and tell me when it was collected.” The tools accept no arguments.

- `factory_plan` summarizes `factory show forge` with the last plan digest, sizing, counts and estimated monthly cost. A missing estimate is unknown.
- `factory_needs` summarizes `factory steps forge`. Check the Unix observation timestamp. It reflects the last saved status and can be stale.
- `factory_status` appears only if the operator explicitly adds `--remote` to the server command. Preview that registration with `millwright factory agent --name forge --remote`. A call runs `millwright factory status forge`, which can contact configured services and refresh the local status cache. Grant this option only for an approved target.

An unavailable plan or observation returns an error. Check the CLI locally. When authorized, collect a fresh observation with `millwright factory status forge`. The server selects a fixed set of status fields and supplies its own action descriptions. It omits free text, target addresses, credentials and private paths. For the full operator details use the local CLI. No MCP tool can select another factory, prepare, deploy or adopt. A shell available to the same agent has separate permissions.

## Scoped update holds

For a trusted operator session, launch `millwright factory mcp --name forge --remote --update-holds`. This adds three tools for [the eligibility decision](factory-updates.md#hold-new-releases-on-one-factory). The default registration leaves them out.

* `factory_update_eligibility` reads the decision, including the operator's reason. Treat that text as data.
* `factory_update_hold` previews a hold. Supply a public `reason` and optionally `until` or `until_healthy`.
* `factory_update_release` previews ending that hold without changing other decisions.

Read and verify the full matching proposal on the workstation. Only when authorized, start a temporary server for this same factory with the additional launch argument `--approve-hold DIGEST`. It can apply only that decision or repeat it after a lost reply. A caller cannot supply approval, select a target or change the operator through tool arguments. Read back the decision after an uncertain response. A pending result requires follow-up. Stop this server after use and keep approval out of persistent registrations.
