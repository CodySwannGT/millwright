# Let agents outside the factory ask and open tickets

People plan with agents in a chat channel, an editor or a planning tool. Such an agent should know what the factory knows before it proposes something. One program, the door, lets it ask. Any tool that speaks MCP or can send an HTTPS request works. Nothing is open until you start it.

- **One door for each factory.** All projects of the factory are behind it.
- **One key for each place that connects**, such as a channel or an editor. The key lists its projects and says what the place may do.
- Everybody in that place has the rights of the key. Whoever looks after the place decides who is in it.

## What a key allows

| `may` | The place can |
| --- | --- |
| `read` | Ask what is known about its projects and see how their tickets are doing |
| `tickets` | The same, and open tickets |

What is known are decisions, words, goals, answers, observations and open questions. Paragraphs from the projects' documents and lines of their code stay out, because somebody who may know a decision may not for that reason read the source. Add `"source":true` when everybody in the place may read that too. An agent plans better with it.

A ticket from a key is an ordinary ticket of the team. Your tracker shows it when the factory may [put its own tickets on the list](ticket-start.md#put-the-factorys-own-tickets-on-the-list). It starts by itself when the project [lets tickets start](ticket-start.md), within the same limits. Otherwise it waits. A project that works from its [issue lists](factory-github.md#choose-the-primary-queues) takes tickets here only when every ticket may start. Otherwise the answer names the lists, and the agent can open an issue there. One place can open 50 tickets a day.

No key approves anything, answers for a person, changes a setting or sees another project. The owner's own operations are refused.

What an agent reads here leaves the factory and may stay with its tool. Every key shows the titles of all tickets in its projects, also of those that fix a security hole. Passwords and keys are left out of the answers and out of new tickets, as far as they can be recognized. So are signs that nobody can see, because whoever approves a ticket must see all that an agent will read. `left_out` in the answer says so. A ticket's text, its budget and who works on it are not shown.

## 1. Make a key

Look at what it will do first:

```sh
millwright outside.allow '{"id":"team-chat","projects":["web","api"],"may":"tickets","output":"/private/team-chat.key"}'
```

Repeat it with the `approve` value from the answer. The key is then in that new private file and nowhere else. The factory keeps only its fingerprint. Put it into the tool's own store for credentials, then delete the file.

## 2. Start the door

```sh
millwright door
```

It listens on `127.0.0.1:8790`, for programs on the same machine. To reach it from elsewhere, choose one:

- **A tunnel or a proxy you already trust** that offers HTTPS and passes requests on to `127.0.0.1:8790`.
- **Its own certificate:** `millwright door --listen 10.0.0.5:8790 --certificate chain.pem --private-key key.pem`. Without one the door refuses every address that others can reach.

Opening an address to the internet is the owner's decision. Prefer a private network when the tool can reach it. Keep the door running with the service manager of the machine, as the same user and with the same `MW_HOME` as the factory. It may be stopped at any time and holds no state. After an update it goes on with the new version of the factory. Restart it at your convenience, so that it also offers what is new in the door itself.

## 3. Connect

**A tool that speaks MCP** needs the address and one header. Most take a form like this:

```json
{
  "mcpServers": {
    "factory": {
      "type": "http",
      "url": "https://factory.example.com/mcp",
      "headers": { "Authorization": "Bearer ${FACTORY_KEY}" }
    }
  }
}
```

It then finds `projects`, `project_knowledge`, `project_tickets` and, with the right key, `open_ticket`. The door speaks MCP 2026-07-28, 2025-11-25 and 2025-06-18. There is no sign-in page. A tool that can only connect through OAuth needs a proxy that adds the header.

**Any other tool** sends plain requests with the same header and gets the same answers:

| Request | Body or parameters |
| --- | --- |
| `GET /projects` | |
| `POST /ask` | `{"query":"refunds","project":"web"}` |
| `GET /tickets` | `project`, `state` (`open` or `all`), `offset` |
| `POST /tickets` | `{"title":"...","text":"...","link":"https://...","project":"web"}` |

```sh
curl -sS https://factory.example.com/ask -H "Authorization: Bearer $FACTORY_KEY" -d '{"query":"refunds","project":"web"}'
```

`project` can be left out when the key covers only one. Sending the same ticket again gives the same ticket, so a lost answer is no reason not to try again. That holds after somebody rejected it too. Once the work is done, the same words open a new one. Errors have a short `error` and often a `message` that says what to do.

## Change or take away

```sh
millwright outside.list
millwright outside.revoke '{"id":"team-chat","expected":REVISION}'
```

A key that is taken away is useless at once, without a restart. To change its projects, its rights or `source`, repeat `outside.allow` with `expected` and without `output`. The place keeps its key, and what you do not name stays as it is. To replace the key, name a new `output`. The old one ends. `expires` ends it at a given time in UTC seconds, and `null` takes that end away. A key that has ended never comes back. The place needs a new one.

After a restore from a backup there are no keys. Make new ones. An older version of the factory knows no keys and accepts none. They work again after the next update.

## What keeps the door safe

- The factory decides about every request anew. The door holds no rights of its own.
- A key that nobody gave out is refused at the door. Guessing starts no work in the factory and takes no turn from those who have a key.
- 60 requests a minute for each key. 4 run at the same time, and the next ones wait for their turn. One caller from elsewhere gets 16 of the 64 connections, and each ends after 90 seconds. Behind a tunnel or a proxy all callers look the same to the door, so limit connections there.
- Questions read beside the factory's own work and never hold it up.
- Requests from a web page are refused unless you name the page with `--origin`. Everybody who opens that page can find the key in it, so do that only for a page of your own.
- It writes no log of keys, questions or answers. `outside.list` shows when a key was last used.
- What was learned in a conversation belongs in the factory or the repository. A tool's own memory is a convenience and never the source.
