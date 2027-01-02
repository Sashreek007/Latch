# Latch

Latch is a Python library for AI agents that survive a crash. It saves each step in Postgres, so if a worker dies, another one goes on. And if nobody can say whether a payment or an email went out, Latch doesn't guess. It finds out, or it asks you.

![A worker is killed in the middle of a refund. Another one finishes it, and it's only paid once.](docs/demo.gif)

That's a real recording of [`scripts/demo.sh`](scripts/demo.sh), with nothing cut out. Only the colors are added. The worker is killed right after the payment service has paid, and before the worker could write that down. The next worker only knows "it was sent". It sends the same request with the same key again, and the customer gets the money once.

## The same crash, with other tools

An agent refunds $8, ships a new mug or writes an email. Its worker sends the request, and then it's killed with `kill -9`. After a restart, how often did it really happen? I counted in the records of the services, not in what the agent says.

| The worker dies, and | Action | Plain loop | LangGraph | DBOS | Latch |
|---|---|---|---|---|---|
| the request got lost | refund | once | once | once | once |
| the request got lost | parcel | once | once | once | once |
| the request got lost | email | once | once | once | once, and it asks a person |
| the reply got lost | refund | **twice** | once | once | once |
| the reply got lost | parcel | **twice** | once | once | once |
| the reply got lost | email | **twice** | **twice** | **twice** | once, and it asks a person |
| the request is late | refund | **twice** | once | once | once |
| the request is late | parcel | **twice** | **twice** | **twice** | once |
| the request is late | email | **twice** | **twice** | **twice** | once, and it asks a person |

That's 100 runs for each box, so 3,600 crashes, with Latch 1.0.0, LangGraph 1.3.6 and DBOS 3.9.0 on 2027-01-02. Every single run is in [`compare/results.csv`](compare/results.csv), and the code for each version is one short file in [`compare/`](compare). They follow the documentation of each project, including keys and looking first. If you see a mistake in one, please tell me.

Two things to know about these numbers:

- **A late request takes 6 seconds here.** LangGraph and DBOS look for the parcel right after the restart, find nothing and ship another one. If they waited long enough first, they'd get it right too. Latch knows from the tool how late a request can be, so it waits for that.
- **The person is a script.** It looks into the email service's own record once everything has arrived, so it's always right. A real person can be wrong, and then there can be two emails or none. If the email wasn't sent, Latch tells the agent, and the agent writes it again.

So what does it mean?

- **If a service takes a key, all three engines are equally good.** Then you don't need Latch for that.
- **The difference is what has no key.** LangGraph and DBOS run an interrupted step again, and [both](https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency) [say so](https://docs.dbos.dev/architecture) in their documentation. Latch has saved that it was sent, so it waits, looks, or asks a person.
- **That has a price.** A person has to look after each interrupted email, even if it was never sent.

## Why this is hard

If a worker sends something and hears nothing, there are three possible reasons: the request got lost, the reply got lost, or the request is still on its way. From the inside they look the same. If you try again, you may pay twice. If you don't, you may never pay.

So each tool tells Latch what its service can do, and Latch does what's safe:

| Kind | What the service offers | After a crash, Latch |
|---|---|---|
| `read` | It only looks at things | does it again |
| `local` | It writes to your own tables, in the same Postgres | has nothing to do. It was saved together with the log, or not at all |
| `keyed` | It takes a key and ignores repeats | sends it again with the same key |
| `lookup` | You can ask if it happened | waits until it can't arrive any more, then asks |
| `blind` | None of these | stops and asks a person |

```python
@tool(kind="keyed", key_lifetime=timedelta(hours=23), spends="refunds", ask_above=usd("50"))
async def refund(key: str, order: int, amount: Money) -> str:
    """Give a customer their money back."""
    ...  # ask your payment service, and give it the key


agent = Agent(
    name="refunds",
    model=Claude("claude-sonnet-5-6"),
    tools=[refund],
    budgets={"model": usd("0.50"), "refunds": usd("300")},
)
```

That's nearly all you write. [Your own agent](examples/README.md#your-own-agent) has a complete one that runs without an account.

Each action is saved before it's sent, and again when there's a result. A worker borrows a run for 30 seconds at a time, which is called a **lease**, and renews it while it works. If it dies, the lease ends, and another worker goes on. Postgres is the only server you need.

**Money:** a run has a budget for the model and for its tools. The money is set aside before something is sent, in the same save, so a crash never loses track of it. **Approvals:** above an amount that you choose, a person has to say yes. The yes only counts for exactly this action.

## How I know that it works

**A crash lab.** It stops a worker at every place where that could matter: before and after each save, and before and after each request. It dies there, or freezes and wakes up later, or a person cancels the run at that moment. 39,168 small cases run each night, and after each one, five promises are checked:

1. Nothing is silently done twice.
2. Nothing is silently lost.
3. Only one worker at a time can change a run.
4. Never more is spent than the budget allows.
5. Nothing risky happens without a yes.

39,099 of them keep all five. The other 69 are all in one known gap, which is the first point under [What it can't do](#what-it-cant-do).

**Planted bugs.** A test that always passes is worth nothing. So there are ten bugs to plant in Latch, like a worker that saves without checking if it still has the run. The lab has to notice each of them, every night.

```bash
uv run latch-lab run --quick                                 # every place once, in two to three minutes
uv run latch-lab run --case keyed/reply-lost/plain --bug B2  # the story of one case, with a bug
```

## How fast it is

A step is one call of the model or of a tool, with everything that Latch saves for it. Here, the model and the tools answer at once, so this is only what Latch adds:

| | Apple M2 Pro | GitHub's Linux, 4 processors |
|---|---|---|
| One step, at the median | 9.6 ms | 7.9 ms |
| 8 workers together | 409 steps a second | 330 steps a second |
| After `kill -9`, until another worker goes on | 23.5 s at the median, 30.7 s at most | 24.6 s, 30.3 s |

The last one is mostly waiting for the lease to end, which is 30 seconds. It can be shorter, but then a worker that's only slow loses its run more often.

## Try it

You need [uv](https://docs.astral.sh/uv/), which installs Python and the libraries by itself, and [Docker](https://docs.docker.com/get-started/get-docker/) for the database. No account and no key. Port 5432 has to be free, so stop your own Postgres if you have one.

```bash
git clone https://github.com/Sashreek007/Latch.git
cd Latch
scripts/demo.sh
```

It takes about ten seconds, after everything is downloaded. Then there's [a tour of the examples](examples/README.md): all five kinds of tools, budgets, approvals, and the same agent with Claude.

## In a browser

`uv run latch web` prints a link that signs you in, and nobody else can reach it. Until the page itself is there, it only answers programs like `curl`, under `/api`.

If others should reach it too, they can sign in with GitHub. Only one account gets in, because whoever can say yes can spend money:

1. On GitHub, go to Settings, Developer settings, OAuth apps, and create one. Its callback URL is the address of your page with `/api/login/github/back` at the end. On your own computer, that's `http://127.0.0.1:8400/api/login/github/back`.
2. Put these into a file called `.env`. Git ignores it.

```bash
LATCH_GITHUB_ID=...          # from the app's page
LATCH_GITHUB_SECRET=...      # the same
LATCH_GITHUB_USER=...        # your account's number: gh api user --jq .id
LATCH_ADDRESS=https://...    # where people open it. Leave it out on your own computer
```

3. Start it with `uv run --env-file .env latch web`. With `--host 0.0.0.0`, others can reach it. Latch doesn't do HTTPS itself, so it needs a program in front of it that does, like Caddy.

## What it can't do

- **Stop a request that's already leaving.** If a worker freezes in the last instant before it sends, and wakes up after another one has taken over, its request still goes out. With a key that's harmless. Without one, it can happen twice.
- **Check what a service promises.** If it forgets a key too early, or says no and later yes to the same key, Latch can't know. An answer like "another request with this key is running" (409) isn't a no, so your tool shouldn't treat it as one.
- **Settle an email alone.** After a crash in the middle of one, a person has to look, even if it never went out. In the comparison that was 300 questions, and 100 of them were about emails that were never sent.
- **Tell somebody.** `latch waiting` lists the runs that need a person, but nobody gets a message.
- **Replace Temporal or DBOS.** They can do much more, and many people rely on them. Latch looks closely at one problem.

I built it to learn how this works, and it isn't used in production anywhere.

## Similar projects

They had some of these ideas too, and it's worth looking at them:

- [Sluice](https://github.com/samarthamp/Sluice-Durable-Agents) also sorts tools by what they do, and undoes the steps of a path that the agent has left.
- [durable-agent-workflows](https://github.com/harizibamv/durable-agent-workflows) is an engine in Go for weekly payouts, with approvals that can take a day, and load tests.
- [Bide](https://github.com/bide-ai/bide) is a Go library that also stops if nobody knows what happened. Its approvals are signed.
- [rewind](https://github.com/kokinedo/rewind) can start a second run from any step of a first one. It has a simulator with planted bugs too.

## Working on it

```bash
scripts/check.sh           # the style, the types and which folder uses which
uv run pytest              # needs no sign-in
uv run latch-lab speed     # the numbers above, in about seven minutes
uv run --group compare python -m compare.crash --runs 1                # a small round of the comparison
ASK_CLAUDE=yes uv run pytest tests/test_stories.py   # with the real Claude, for about 5 cents
```

The first version of Latch, in TypeScript, is saved under the tag [`typescript-version`](https://github.com/Sashreek007/Latch/tree/typescript-version).

## License

MIT. See [LICENSE](LICENSE).
