# Latch

Latch runs AI agents that survive crashes without doing the same thing twice.

It's being rebuilt in Python. So far it can run one small example agent, with a model that follows a script. The first version, in TypeScript, is saved under the tag [`typescript-version`](https://github.com/Sashreek007/Latch/tree/typescript-version).

## Try it

You need [uv](https://docs.astral.sh/uv/), which installs Python and the libraries by itself, and [Docker](https://docs.docker.com/get-started/get-docker/) for the database.

```bash
docker compose up --wait   # start Postgres
uv run latch migrate       # create the tables
uv run latch start support "Where is order 1042?"
uv run latch work          # press Ctrl-C halfway, then type it again
```

`latch work` keeps looking for runs until you press Ctrl-C. Then it finishes the step it's in and gives its run back, so another worker can carry on right away. Press Ctrl-C again to stop at once. If a worker crashes, its run has to wait up to 30 seconds.

Before Latch uses a tool, it saves that it's about to. So if a worker dies in the middle, the next one knows that the tool may have been used. A tool that only reads is simply used again. A tool for a service that recognizes a repeat gets a key from Latch. It's the same key for every try, so the service does it only once. If the service can't do that, but can be asked what it did, Latch waits until the request can't arrive any more, and then asks. It only sends it again if the service doesn't know about it. Any other tool could do harm the second time, so Latch doesn't use it again, and the run has to wait for a person.

A tool that writes to your own tables never has that problem, if they're in the database that Latch uses. Then its change and Latch's event are saved together, or not at all. The second example does that. It needs the shop's own table, so create it once:

```bash
docker compose exec -T postgres psql -U latch < examples/support/tables.sql
uv run latch start notes "The handle of order 1042 is broken"
uv run latch work
```

If a run has an error, for example in a tool, the worker saves it and goes on with the other runs. It tries that run again after about 1, 2, 4, 8 seconds and so on, and later if the service asks for that. If the eighth try fails too, after two to three minutes, the run has to wait for a person. `latch waiting` lists all runs that need a person, and says why. If Postgres goes away, the worker tries to connect again every second, and carries on when it's back.

A run that isn't finished after 50 steps is probably going in circles, so Latch stops it. It's in the list of `latch waiting` too.

`uv run latch runs` lists all runs and where each one is. `uv run latch show` and a run's id prints everything that happened in it. `uv run latch check` and a run's id works out from these events how the run's tables have to look, and tells you if something doesn't fit.

The third example makes a refund with a pretend payment service, which is a program of its own. So you need three terminals:

```bash
uv run python -m examples.services.payments
uv run latch start refunds "My mug arrived broken"
uv run latch work
```

Before you start the worker, tell the service to lose its next reply. It makes the refund, but says nothing. Latch gives up after 5 seconds and sends it again, and there's still only one refund:

```bash
curl -X POST http://127.0.0.1:8001/lose-next-reply
curl http://127.0.0.1:8001   # what the service really did
```

With `/take-a-break` at the end, the service is too busy for 30 seconds, and it says so. Then Latch comes back after that, and not after a second. Each tool also has a time limit, which is 10 minutes if it doesn't say anything else.

The fourth example sends a new mug with a pretend warehouse. It would ship two mugs for two requests, so Latch has to ask it. Make the next request 30 seconds late, and see that Latch doesn't ask too early:

```bash
uv run python -m examples.services.warehouse
curl -X POST http://127.0.0.1:8002/delay-next-request
uv run latch start replacements "My mug arrived broken"
uv run latch work
curl http://127.0.0.1:8002   # only one parcel, after about a minute
```

The fifth example sends an email, and nobody can ask that service what it has sent. If its reply gets lost, only a person can find out. You're the person:

```bash
uv run python -m examples.services.emails
curl -X POST http://127.0.0.1:8003/lose-next-reply
uv run latch start emails "My mug arrived broken"
uv run latch work
curl http://127.0.0.1:8003   # look if the customer got it
uv run latch waiting         # shows what to type, with the run's id
```

With `latch answer` you say if it happened, and the run goes on. A run that was stopped, or that had eight errors, goes on with `latch continue`. It gets eight more tries and 50 more steps.

An agent can say how much each of its runs may spend on what. Latch sets the money aside before anything is sent, so a crash never loses track of it. The agent `thrifty` has a pretend price for its model and a budget of 6 cents, which isn't enough for its second question:

```bash
uv run latch start thrifty "Where is order 1042?"
uv run latch work
uv run latch waiting         # says how much is left, and what to type
```

`latch continue` with `--add 0.50` gives the run 50 cents more. There can be a limit for all runs together too. If a run has its own budget with the same name, both count:

```bash
uv run latch budget refunds 1000
uv run latch budgets         # with a run's id, also that run's own
```

A tool can say above which amount a person has to approve it. For the mug shop's refunds, that's $50. So this one waits for you, and nothing is sent before you say yes:

```bash
uv run python -m examples.services.payments
uv run latch start big_refunds "All 20 mugs arrived broken"
uv run latch work
uv run latch waiting         # shows both commands, latch approve and latch refuse
```

The yes only counts for exactly this action. If its amount is changed after that, or the tool is, Latch doesn't send it and asks again.

The agent `everything` uses all five tools in one run. Start all three services, and tell each one to lose its next reply.

### With a real model

So far, all models only followed a script. The agent `helper` asks Claude. That costs real money, usually one or two cents for each run, and the run's budget is 50 cents. It needs all three services and a sign-in:

```bash
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
export LATCH_AGENTS=examples.support.claude
uv run latch start helper "My mug from order 1042 arrived broken. I'd like my money back."
uv run latch work
```

Two more customers to try. Claude may refund $220, but not without you, so `latch waiting` has something for you:

```bash
uv run latch start helper "All 20 mugs of order 1045 arrived broken. I'd like all my money back."
uv run latch start helper "My mug from order 1042 arrived broken. Please send me a new one, and write me an email when it's on its way."
```

A worker only takes the runs of agents that it knows, which are those in `LATCH_AGENTS`. All other runs stay ready for another worker.

It's Claude Sonnet, unless `CLAUDE_MODEL` says `claude-opus-5-6`. If Claude says no, or its answer is cut off, the run waits for a person. What Claude is told is saved with each run, so you can edit the agent while its runs are still going.

## Working on it

```bash
scripts/check.sh           # check the style, the types and which folder uses which
uv run pytest              # run the tests. They need no sign-in.
uv run latch-lab run --quick   # crash a worker at every place, in about a minute
uv run latch-lab speed     # how fast it is, in about five minutes
uv run --group compare python -m compare.crash --runs 1   # the same crash for Latch, LangGraph, DBOS and a plain loop
ASK_CLAUDE=yes uv run pytest tests/test_stories.py   # with the real Claude, for about 5 cents
```

## License

MIT. See [LICENSE](LICENSE).
