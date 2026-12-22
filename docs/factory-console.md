# Watch a factory and ask it questions

A ready `rex` check means the Rex server answers. It opens no session and shows nothing about the factory. Add the optional console when an operator expects to watch the factory or talk to it. It needs an AWS factory with [Rex access](factory-access.md) and this release or newer installed on the host.

| Choice | Rex session | What you get |
| --- | --- | --- |
| `observe` | `factory` | A live view of admissions, running work, open questions, the queue and recent events |
| `converse` | `ask` | Questions answered by Claude from live factory state, and changes you approve there |

Select either, both or neither. An unselected part reports `off` and never affects readiness.

## Preview and apply

```sh
millwright factory example console | jq '.result + {converse:"claude"}' > console.json
millwright factory console forge --config console.json
millwright factory console forge --config console.json --approve CONSOLE_DIGEST
```

Leave `converse` empty for the view alone. The digest covers the choices, the controller and the programs that will run. The host refuses a different release. A user service recreates a session after a restart, an upgrade or an accidental close. It only ends sessions it created, even when another has the same name.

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

## Readiness

`millwright factory status forge` reports both parts.

- `observe` is ready when the text on the session's screen names this controller and is under three minutes old. An empty shell, a frozen view or another factory's view fails.
- `converse` is ready when the login is stored, the session is running and a check passed with these programs in the last seven days. Status never asks the model a question.

## Remove

```sh
millwright factory console forge --disable
millwright factory console forge --disable --approve WITHDRAWAL_DIGEST
```

This ends both managed sessions and removes their service. Rex access, other sessions and the agent login remain. Disable the console before changing its choices. Withdrawing Rex access also stops the console, and it returns if Rex is enabled again. You can still disable it while Rex is stopped.
