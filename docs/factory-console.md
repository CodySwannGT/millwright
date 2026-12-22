# Watch, ask or work on a factory from Rex

A ready `rex` check means the Rex server answers. It opens no session and shows nothing about the factory. Add the optional console when an operator expects to watch the factory, talk to it or work on it directly. It needs an AWS factory with [Rex access](factory-access.md) and this release or newer installed on the host.

| Choice | Rex session | What you get |
| --- | --- | --- |
| `observe` | `factory` | A live view of admissions, running work, open questions, the queue and recent events |
| `converse` | `ask` | Questions answered by Claude from live factory state, and changes you approve there |
| `claude_session` | `claude` | Claude Code itself, running on the host with full access |
| `codex_session` | `codex` | Codex itself, running on the host with full access |

Select any of them or none. An unselected part reports `off` and never affects readiness.

## Set up a factory from start to finish

Repeat these steps for each factory. An operator agent with the `millwright-operator` skill can run all of them except the ones marked for the owner.

1. Include `claude` and `codex` in the factory's `agents` when you [deploy it](operator.md#prepare-a-proposal). Both sessions and `ask` depend on this list.
2. Apply [private access](factory-access.md) with `rex` set to true. The owner signs in to Tailscale.
3. Connect a computer and [add each phone's key](factory-access.md#add-a-phone-or-another-device). The owner compares the fingerprints.
4. The owner signs in for `ask` with `millwright login --factory forge --anthropic`.
5. Preview and apply all four sessions as shown below.
6. The owner opens `claude` and `codex` once and signs in to each.
7. Run `millwright factory console forge --check`, then `millwright factory status forge`. The rows `rex`, `observe`, `converse`, `claude_session` and `codex_session` read `ready`.
8. The owner opens all four sessions from each device. A ready status does not prove that a device can connect.

## Preview and apply

```sh
millwright factory example console | jq .result > console.json
millwright factory console forge --config console.json
millwright factory console forge --config console.json --approve CONSOLE_DIGEST
```

The template selects all four. Remove a session whose agent is not in the factory's `agents`, and any part you do not want, before the preview. For the live view alone, use `{"observe":true}`. The digest covers the choices, the controller and the programs that will run. The host refuses a different release. A user service recreates a session after a restart, an upgrade or an accidental close. It only ends sessions it created, even when another has the same name.

Connect with your Rex client and list the sessions with `rex ls`. To use a phone, [add its key](factory-access.md#add-a-phone-or-another-device) first. Text wraps to fit the screen. The console sends no notifications. Keep your own work in a separate session, because the service replaces a managed session when its program ends. The view refreshes every 15 seconds while a client is attached and every minute otherwise. Workers return their output when they finish, so the view shows their state, elapsed time and events rather than a live transcript.

## Ask questions

The converse part needs `claude` in the factory's `agents` and a login on that factory. The owner signs in from a private terminal. Then verify one real question.

```sh
millwright login --factory forge --anthropic
millwright factory console forge --check
```

The check and every question use that login's subscription. The check asks the agent for a one-time code that exists only in the live factory status it must read. It proves the login, the sealed connection and the controller together. Repeat it after seven days, a failure or an upgrade that changes the console.

Each question runs in a new container with no terminal, repository, host files or built-in tools. It reaches a fixed set of operations over a private socket.

| The agent can | Only after you type yes in that session | Not available |
| --- | --- | --- |
| Read status, a ticket, events and open questions | Pause or resume admissions, or answer an open question | Start, authorize, merge or deploy work, or change settings |

The prompt belongs to the host process. Instructions hidden in a ticket, a model reply or settings planted in the login volume cannot answer it. It shows the whole stored question, its options and the exact answer. A question or answer too long to show in full must be answered from your computer. Anything typed before the prompt appears is discarded. When automatic dispatch is on, resuming can start eligible work, and the prompt says so.

The container holds that login and has outbound network access, which is not limited to the model provider. Treat questions and factory state sent to it as shared with the provider.

## Work directly with Claude Code or Codex

`claude_session` and `codex_session` open the agent's normal screen, with its own tools. Each needs its agent in the factory's `agents`. The owner opens the session and signs in there once. This sign-in belongs to the host account. It is separate from the login that workers and `ask` use.

**These sessions are not sealed.** The agent runs as the factory's owner, which can control Docker and amounts to administrator access to the host. It can start, merge or deploy work that this account can reach. Millwright adds no approval step there. An agent there could also answer a prompt in `ask`.

Both start in automatic approval. Claude Code uses its auto mode. Codex sends its approval requests to its automatic reviewer and works in a sandbox. Each approves routine actions itself and holds back what it judges risky. That judgment can be wrong, and tickets and code can contain hidden instructions. Change the mode inside the agent when you want to approve each step yourself. Use `ask` when you only need answers. Anyone whose SSH key reaches the host can open these sessions, and already has the same access without them.

Each agent starts in `~/operator` with short notes about the factory. Edit them freely. An agent and the processes it starts share a limit of a quarter of the host's memory, which protects running jobs. Containers and services it starts are not included.

Each time an agent opens, it first updates to its publisher's latest version in `~/.local`. Claude Code uses its own updater. Codex comes from the npm registry, and Millwright checks the published digest. Press Ctrl-C to skip the update. If one fails, a version that already works opens. Workers and `ask` keep the version pinned by the Millwright release.

After you close an agent, press Enter in its session to open it again. Closing the session itself in any Rex client ends the conversation on every device, and the service opens a new session. A service restart or an upgrade leaves an open conversation alone. Restarting the host or Rex ends it, and so does a rollback to a release without these sessions. The agent's own resume command can bring a conversation back.

## Readiness

`millwright factory status forge` reports each part.

- `observe` is ready when the text on the session's screen names this controller and is under three minutes old. An empty shell, a frozen view or another factory's view fails.
- `converse` is ready when the login is stored, the session is running and a check passed with these programs in the last seven days. Status never asks the model a question.
- `claude_session` and `codex_session` are ready when the agent is open in its session and reports that it is signed in on the host. This does not test a reply.

## Remove

```sh
millwright factory console forge --disable
millwright factory console forge --disable --approve WITHDRAWAL_DIGEST
```

This ends every managed session, including an open conversation and the processes its agent started, and removes their service. If any of them is still running, the command fails and can be repeated. It does not find containers, services, scheduled jobs or other Rex sessions that an agent created. Check for those yourself. Rex access, other sessions, `~/operator` and every agent sign-in remain. To remove a direct sign-in, sign out in that session first. Disable the console before changing its choices. Manage direct sessions with this release of `millwright` or newer, because an older copy does not list them. Withdrawing Rex access also stops the console, and it returns if Rex is enabled again. You can still disable it while Rex is stopped.
