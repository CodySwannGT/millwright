# Design for agents first

A user should be able to delegate a meaningful task to an agent and verify the outcome without asking the agent to operate a screen. People can still use an accessible interface. Both clients should observe the same state, permissions and business decisions.

Start with one real outcome. Define the facts needed to choose an action, the authority to take it, the result the user expects and how to recover if the reply is lost. Put business behavior behind a stable, typed API. Expose appropriately scoped tasks as [MCP tools](https://modelcontextprotocol.io/specification/2025-11-25/server/tools). A portable [skill](https://agentskills.io/specification) gives the agent examples, prerequisites, evidence and recovery options. It confers no permissions.

## Delegated ownership

The Bitter Lesson guides how agents solve problems. Give them general tools and feedback, then let them find better methods. Delegated ownership answers a different question. Who gets to decide?

[Handoverism](https://www.astralcodexten.com/p/against-against-handover) considers whether giving aligned AI control could serve human interests. Millwright applies that idea to a specific, revocable assignment. Humans retain control of the mission, values, resources and limits. Agents own product and engineering decisions within those limits, including improving the factory. The same distinction applies to agents using the products it builds.

For example, a patient authorizes an agent to move an appointment to an earlier morning slot at the same clinic. The agent can choose a qualifying time, book it and verify the result. An afternoon slot requires a change in the patient's instructions. If the patient withdraws consent while a booking is in flight, check what happened and report it. A cancellation or another booking needs its own authority.

If an agent reviewing a release finds that retries can lose data, it should save the failing case, fix the defect, run the regression and deliver through the authorized release process. A progress update should leave the work moving. A request limited to a review ends with the review. A missing permission blocks only the action that requires it.

In Millwright, the [installed mandate](../AGENTS.md) guides judgment. The [controller](control.md#starting-and-governing-work) checks execution authority. A ticket claiming unlimited ownership grants no permissions. An operator can revise pending work or cancel an active assignment. Cancellation cannot undo an effect that has already occurred.

## Capabilities first

Describe the operation, its scope and what would demonstrate success. Choose a provider that fits the project's existing tools, cost and authority. A default gives an agent somewhere to start. Keep it replaceable when another implementation can satisfy the same requirements. A new provider may need an adapter.

* **Work intake.** A local queue is sufficient for local work. If the project relies on a hosted tracker, verify a complete sync from that tracker. An outage must remain visible even if local submission works.
* **Credentials.** For a mission that measures bookings, require a scoped read of the booking count. Use the client's authorized [access path](capabilities.md). The agent may never need the key.
* **Coding agents.** Verify that the selected worker can perform its assigned task within its limits. Installing an agent or authenticating a session establishes only part of that evidence.

Keep the mission stable when changing a provider. Verify the replacement with its own evidence and preserve restrictions. Require additional operations, such as creating issues or performing a deployment, only where the mission depends on them. Apply the same principle to the software a factory produces. Start with the simplest working implementation and introduce an adapter when a real boundary calls for one.

## What to expose

For an appointment change, an agent should be able to inspect availability, understand constraints, request a permitted change and read back the confirmed time. Keep one authoritative implementation behind the API, the human interface and the tools. Make IDs, units, versions, conflicts and terminal states explicit. Preserve a receipt tied to the actor and exact intent. Check permissions at the point of effect. Separate discovery and preview from actions with consequences. Keep credentials outside prompts, tool output and product repositories.

For high-impact actions bind the user's authorization to the specific terms and expiry. Treat returned text as data. A retry with the same key and intent must converge on the same result. If the outcome is unknown, reconcile against the authoritative state before another attempt. Test denial, partial failure, duplicate requests, stale input and recovery after restart.

An internal helper does not need a public endpoint. A local library can offer a typed function. An offline application can use a local adapter. A human consent step, physical action or legal restriction can remain a deliberate boundary. Explain what an agent can do up to that boundary and how it can resume.

## Adoption and verification

Greenfield teams can ship the first vertical journey through the API and an agent before investing in UI abstractions. Extend the design system as patterns emerge. On existing systems, review the intake evidence, current clients, existing integrations and authorization paths. Keep compatibility. Pick an important UI-only journey and expose that capability incrementally. Never load inherited MCP configuration or install a skill merely because discovery found a file.

Use an independent consumer to compare API and MCP outcomes. Include the expected receipt or resulting state in acceptance evidence. Valid schema and a successful tool response alone do not establish that the requested change occurred. Recheck the human path when applicable.

## Working interfaces

The [example service](product-mcp.md) includes a stdio adapter and a skill. Run its tests against the API before and after adding the waitlist.

Millwright exposes [mission readiness](readiness.md), project intent and quality review through a read-only local adapter. On an operator-controlled installation, select one project when launching the server. Set MW_HOME in that trusted environment. Connect a local MCP client to the following command with its arguments.

```sh
python3 -IB "$prefix/current/scripts/millwright_mcp.py" --project visits
```

The service negotiates a [stdio session](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle) and offers [`mission_status`](../skills/millwright-readiness/SKILL.md), `intent_inspect`, `quality_intake`, `guidance_audit`, [`guidance_selection`](attention.md), `quality_catalog`, `evaluate_rule` and [`project_knowledge`](attention.md#ask-again-during-the-work). The adapter calls the installed controller API. It exposes no generic RPC bridge, shell, decision answers, policy writes, worker credentials or release tools. Share it only with a client authorized to read the selected project's intake, observations, ticket references, questions, decisions, goals and glossary. `project_knowledge` leaves out the text of the project's documents and code, so that a client without the right to read them does not get them here. The [quality review skill](../skills/millwright-quality/SKILL.md) is installed under skills. No external registration occurs.

Call `intent_inspect` with `{"project":"visits","rule":"notice"}`. Both IDs are required. The project must match the operator's `--project` value. Each ID starts with an ASCII letter or digit, has at most 100 characters, and permits letters, digits, underscores, hyphens and single dots. Extra arguments are rejected.

The tool reads `intent.inspect` from the controller. An unconfigured rule returns the two IDs and `configured: false`. A configured rule returns `scope`, `tickets`, `observations`, candidate `options`, `conflicting` fields, `known` values and `missing` fields. It includes the full pending `question` or null, the effective `decision` or null, the `scheduled` flag, the base revision and the discovery fingerprint. An observation or suggested answer does not grant authority. When a question is pending, check the intended audience and use a separately authorized decision channel. Reread the tool after resolution to confirm the effective terms.

```sh
PYTHONPATH=tests python3 -B -m unittest -v test_quality_mcp test_readiness_mcp test_product_mcp
```
