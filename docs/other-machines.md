# Work on other machines

When the factory's own machine is full, it can run the next session on another machine. Nobody starts that. The owner says once which machine may see which project.

Only the writing of a change goes out. The budget, the time limit, the check of the scope, the commit, the independent check and the release stay in the factory. With only one machine nothing changes.

## When work goes out

The factory looks at its own machine first. A ticket goes out when the only reason to wait is that this machine has no slot left or is too busy ([several tickets at once](execution.md#several-tickets-at-once)). It goes to the machine with the most free slots that meets all of these:

- The project names it in `policy.workers`.
- It is signed in to the provider of an agent that may work on the ticket. An agent that is paid by key never goes out, because its key stays in the factory.
- It answered the last time, or its pause is over.

A session on another machine takes one of that machine's slots and none here. When it is done, the rest happens here. Finished work that waits for its check never goes out.

The attempt records the machine in `place`.

## Set up a machine

The machine needs Python 3, Docker, an image with the agent's client and a login of its own. It gets no login to the factory and no access to the code host.

1. **Sign in on that machine.** Use a Docker volume that holds only the login, and a network that reaches only the provider. See [coding profiles](control.md#coding-profiles). Never copy the login of the factory.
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

Look at it with `millwright list --kind reach`. Stop using it with `millwright worker reach '{"id":"builder1","enabled":false}'`, then remove the line from `authorized_keys`. A session that runs there at that moment still finishes.

## What the other machine guarantees

- **It decides how a session runs:** image, network, memory and its own time limit. The factory cannot ask for more.
- **Each session is closed off.** It has a container of its own, a read-only root, no capabilities and its own copy of the source.
- **Nothing stays.** The source and the client's history are gone when the session ends. Only a renewed login is written back. What a killed process left is removed before the next session in that slot.
- **No factory, no session.** When the connection ends, the container is stopped.

Whoever controls the factory can use the login on that machine, because its sessions run with it. Whoever controls that machine can read the source of the projects it may see, and can return a bad change. The factory checks that change like any other.

## When something goes wrong

| What happens | What the factory does |
|---|---|
| The machine does not answer, is full, or its login or allowance has run out | The ticket goes back in line with the reason `worker_lost` and loses no try. The machine gets a pause of one minute, which doubles with each failure up to an hour. |
| The connection is cut in the middle of a session, or that machine shuts down | The same. The session over there is stopped. |
| The agent fails, runs out of time or changes something outside the scope | The same as for a session here. It counts as a try. |
| The factory's process dies | The session over there is stopped. The ticket is recovered as usual. |

A worker can also [pull a named ticket](ops.md#worker-enrollment) and return a change. That is a separate way for changes that need no agent from the factory.
