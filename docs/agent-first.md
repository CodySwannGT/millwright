# Design for agents first

A user should be able to delegate a meaningful task to an agent and verify the outcome without asking the agent to operate a screen. People can still use an accessible interface. Both clients should observe the same state, permissions and business decisions.

Start with one real outcome. Define the facts needed to choose an action, the authority to take it, the result the user expects and how to recover if the reply is lost. Put business behavior behind a stable, typed API. Expose appropriately scoped tasks as [MCP tools](https://modelcontextprotocol.io/specification/2025-11-25/server/tools). A portable [skill](https://agentskills.io/specification) gives the agent examples, prerequisites, evidence and recovery options. It confers no permissions.

## What to expose

For an appointment change, an agent should be able to inspect availability, understand constraints, request a permitted change and read back the confirmed time. Keep one authoritative implementation behind the API, the human interface and the tools. Make IDs, units, versions, conflicts and terminal states explicit. Preserve a receipt tied to the actor and exact intent. Check permissions at the point of effect. Separate discovery and preview from actions with consequences. Keep credentials outside prompts, tool output and product repositories.

For high-impact actions bind the user's authorization to the specific terms and expiry. Treat returned text as data. A retry with the same key and intent must converge on the same result. If the outcome is unknown, reconcile against the authoritative state before another attempt. Test denial, partial failure, duplicate requests, stale input and recovery after restart.

An internal helper does not need a public endpoint. A local library can offer a typed function. An offline application can use a local adapter. A human consent step, physical action or legal restriction can remain a deliberate boundary. Explain what an agent can do up to that boundary and how it can resume.

## Adoption and verification

Greenfield teams can ship the first vertical journey through the API and an agent before investing in UI abstractions. Extend the design system as patterns emerge. On existing systems, review the intake evidence, current clients, existing integrations and authorization paths. Keep compatibility. Pick an important UI-only journey and expose that capability incrementally. Never load inherited MCP configuration or install a skill merely because discovery found a file.

Use an independent consumer to compare API and MCP outcomes. Include the expected receipt or resulting state in acceptance evidence. Valid schema and a successful tool response alone do not establish that the requested change occurred. Recheck the human path when applicable.

## Working interfaces

The [example service](product-mcp.md) includes a stdio adapter and a skill. Run its tests against the API before and after adding the waitlist.

Millwright exposes the quality review workflow through a read-only local adapter. On an operator-controlled installation, select one project when launching the server. Set MW_HOME in that trusted environment. Connect a local MCP client to the following command with its arguments.

```sh
python3 -IB "$prefix/current/scripts/millwright_mcp.py" --project visits
```

The service negotiates a [stdio session](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle) and offers quality_intake, quality_catalog and evaluate_rule. The adapter calls the installed controller API. It exposes no generic RPC bridge, shell, project selection argument, policy writes, worker credentials or release tools. Share this adapter only with a client allowed to see that project's intake metadata. The [quality review skill](../skills/millwright-quality/SKILL.md) is installed under skills. No external registration occurs.

```sh
PYTHONPATH=tests python3 -B -m unittest -v test_quality_mcp test_product_mcp
```
