# Work on other machines

When the factory's own machine is full, or the allowance of its agents is used up, it can run the next session on another machine. A check can go out too when there is no room. Nobody starts that. The owner says once which machine may see which project, and which machine may check.

Two things go out: the writing of a change, and the commands of its check. The budget, the time limit, the check of the scope, the commit, the meaning of a check's result and the release stay in the factory. With only one machine nothing changes.

## When work goes out

The factory looks at its own machine first. A ticket goes out when nothing else stops it and one of these is true:

- This machine has no slot left or is too busy ([several tickets at once](execution.md#several-tickets-at-once)).
- Every agent that may work on the ticket has [used up its allowance here](ticket-start.md). The other machine has a login of its own. As long as one of the agents may work here, the ticket stays here.

It goes to the machine with the most free slots that meets all of these:

- The project names it in `policy.workers`.
- It is signed in to the provider of an agent that may work on the ticket. An agent that is paid by key never goes out, because its key stays in the factory.
- It answered the last time, or its pause is over.

If both machines are signed in to the same account, the allowance is used up there too. The factory finds that out with one short start, which costs the ticket no try, and then that machine has its pause.

A session on another machine takes one of that machine's slots and none here. The attempt records the machine in `place`.

`explain` names the machine in `place` before the ticket starts, and then says `run` under `next`. A `claim` never sends a ticket out.

## When a check goes out

Also only when this machine has no slot left for it or is too busy. It goes to the least used machine that meets all of these:

- The owner allowed it to check, with `checks` (see below), and it has one of those places free.
- The project names it in `policy.workers`.
- The last check of this project there did not fail because of the machine, or the pause after that is over.

The same commands run there in the same kind of container: the image named by its digest, no network, the same limits for memory, `/tmp`, processes and time. The factory reads the output and decides what it means, exactly as for a check here. For checks of one project the same rules hold wherever they run. See [execution](execution.md). All commands of one check run on one machine. The proof and each of its tests record the machine in `place`.

These checks stay here: products that are tried in a browser, checks that need a prepared environment or belong to a product document, projects or tickets with their own `execution` settings, and everything that belongs to a release.

While every machine that may check is full, no new work starts (`ci_backpressure`).

## Set up a machine

The machine needs Python 3, Docker, an image with the agent's client and a login of its own. It gets no login to the factory and no access to the code host.

1. **Sign in on that machine.** Use a Docker volume that holds only the login, and a network that reaches only the provider. Sign in with a subscription and not with a key: the factory does not see what a session there costs, and nothing ends it. See [coding profiles](control.md#coding-profiles). Never copy the login of the factory.
2. **Write the settings there,** in a file that only its account can read:

   ```json
   {"slots": 2, "seconds": 3600, "memory": "1g", "directory": "/home/worker/sessions",
    "providers": {"claude": {"image": "NAME@sha256:DIGEST", "network": "agents", "volume": "agent-login",
                             "login": [".claude/.credentials.json"]}}}
   ```

3. **Allow the factory's key to do only this.** Copy `scripts/worker_host.py` from this release to the machine and add one line to `authorized_keys` of an account that is used for nothing else:

   ```
   restrict,command="/opt/millwright/worker_host.py /home/worker/sessions.json" ssh-ed25519 KEY
   ```

4. **Add the machine to the factory.** `HOST` is an alias in the SSH configuration of the factory's account, with a pinned host key:

   ```sh
   millwright worker reach '{"id":"builder1","host":"HOST"}'
   ```

   The factory asks the machine which agents are ready and how many slots it has. `slots` takes fewer than that.
5. **Say whose code it may see.** Add `builder1` to `policy.workers` of each project it may work on.
6. **Only if it may check as well:** add `"checks": {"slots": 2, "memory": 1024}` to the settings there. `memory` is the most that one check gets, in MiB. Load the images of the checks there, by the same digest. Then allow it here:

   ```sh
   millwright worker reach '{"id":"builder1","checks":2}'
   ```

   A machine that only checks needs no agent: leave `providers` empty.

**Whoever controls a machine that checks can decide what passes, and so what lands.** Both sides have to agree to it for that reason, and the factory never does it by itself. Do not allow it on a machine where agents can do more than run a closed session.

Take the permission away with `"checks":0`, or with `"enabled":false` when the machine does not answer. From then on nothing lands on a result of that machine: what it passed is checked again. That also holds after the machine gets a new permission or another `host`. What has landed before stays landed, and its release goes on. A landing that was interrupted after its first repository had moved is finished, so that the repositories fit together again.

Look at it with `millwright list --kind reach`. Stop using it with `millwright worker reach '{"id":"builder1","enabled":false}'`, then remove the line from `authorized_keys`. A session that runs there at that moment still finishes.

## What the other machine guarantees

- **It decides how a session runs:** image, network, memory and its own time limit. The factory cannot ask for more.
- **Each session is closed off.** It has a container of its own, a read-only root, no capabilities and its own copy of the source.
- **Each check is closed off too.** It gets no login and no network, and it sees nothing of a check or session before it.
- **Nothing stays.** The source and the client's history are gone when the session ends. Only a renewed login is written back. What a killed process left is removed before the next session in that slot.
- **No factory, no session and no check.** When the connection ends, the container is stopped.

Whoever controls the factory can use the login on that machine, because its sessions run with it. Whoever controls that machine can read the source of the projects it may see, and can return a bad change. The same goes for `_known.md`, the page that goes out with each session: the project's decisions, goals, terms, answers from people, open questions and observations. The factory checks that change like any other.

## When something goes wrong

| What happens | What the factory does |
|---|---|
| The machine does not answer, is full, or its login or allowance has run out | The ticket goes back in line with the reason `worker_lost` and loses no try. The machine gets a pause of one minute, which doubles with each failure up to an hour. |
| The connection is cut in the middle of a session, or that machine shuts down | The same. The session over there is stopped. |
| The same happens with a check, or the machine lacks the image or the memory for it | The check is `unavailable` with the reason `worker_lost`. That says nothing about the change. Checks of this project pause there, by the same times. Sessions and the checks of other projects go on. The whole check runs again, here or on another machine. |
| A test over there fails or hangs | The same as for a check here. |
| The agent fails, runs out of time or changes something outside the scope | The same as for a session here. It counts as a try. |
| The factory's process dies | The session over there is stopped. The ticket is recovered as usual. |

The machine's record says in `detail` what it answered the last time it failed, and in `resting` the same for the checks of each project.

A worker can also [pull a named ticket](ops.md#worker-enrollment) and return a change. That is a separate way for changes that need no agent from the factory.
