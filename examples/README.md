# A tour of the examples

All of them are about a small shop that sells mugs. The models only follow a script, so you need no account and no key. Only the last one asks the real Claude.

Start Postgres and create Latch's tables. You only need this once:

```bash
docker compose up --wait
uv run latch migrate
```

Two things for the whole tour:

- **`latch work` and the services never end by themselves.** So give each of them a terminal of its own, and stop them with Ctrl-C. One worker is enough for the whole tour.
- **Latch prints commands for you, like `latch answer ...`.** Put `uv run` in front of them, or type `source .venv/bin/activate` once in your terminal.

## 1. Only look: `support`

```bash
uv run latch start support "Where is order 1042?"
uv run latch work          # the run takes two seconds. Press Ctrl-C after one, then type it again
```

The worker prints what it saves. Number 1 was the customer's question, which `latch start` has saved:

```text
4e9d4398    2  action_planned  model {}                                  it wants to ask the model
4e9d4398    3  action_sent                                               the question is on its way
4e9d4398    4  action_settled  happened: '{"type":"use_tool", ...}'      the model answered: use this tool
4e9d4398    5  action_planned  look_up_order {'order': 1042}             so that's next
```

`latch work` keeps looking for runs until you press Ctrl-C. Then it finishes the step it's in and gives its run back, so another worker can carry on right away. Press Ctrl-C again to stop at once. If a worker crashes, its run has to wait up to 30 seconds.

`uv run latch runs` lists all runs and where each one is. `uv run latch show` and a run's id prints everything that happened in it. `uv run latch check` and a run's id works out from these events how the run's tables have to look, and tells you if something doesn't fit.

## 2. Your own tables: `notes`

This tool writes to a table of the shop. It's in the same database as Latch, so the note and Latch's event are saved together, or not at all. Create the table once:

```bash
docker compose exec -T postgres psql -U latch < examples/support/tables.sql
uv run latch start notes "The handle of order 1042 is broken"
uv run latch work
```

## 3. A service that takes a key: `refunds`

The pretend payment service is a program of its own. Here it's told to lose its next reply: it makes the refund, but says nothing. Latch gives up after 5 seconds and sends it again with the same key, and there's still only one refund:

```bash
uv run python -m examples.services.payments          # in its own terminal
curl -X POST http://127.0.0.1:8001/lose-next-reply
uv run latch start refunds "My mug arrived broken"
uv run latch work                                    # in its own terminal
curl http://127.0.0.1:8001                           # what the service really did
```

It can also be too busy for 30 seconds, and say so. Then Latch comes back after that, and not after a second:

```bash
curl -X POST http://127.0.0.1:8001/take-a-break
```

Each tool also has a time limit, which is 10 minutes if it doesn't say anything else.

## 4. A service that you can ask: `replacements`

The pretend warehouse would ship two mugs for two requests, so Latch has to ask it first. Make the next request 30 seconds late, and see that Latch doesn't ask too early:

```bash
uv run python -m examples.services.warehouse         # in its own terminal
curl -X POST http://127.0.0.1:8002/delay-next-request
uv run latch start replacements "My mug arrived broken"
uv run latch work                                    # in its own terminal
curl http://127.0.0.1:8002                           # only one parcel, after about a minute
```

In that minute the worker prints nothing. It isn't stuck: it waits until the first request can't arrive any more, and asks then.

## 5. A service that says nothing: `emails`

Nobody can ask this service what it has sent. If its reply gets lost, only a person can find out. You're the person:

```bash
uv run python -m examples.services.emails            # in its own terminal
curl -X POST http://127.0.0.1:8003/lose-next-reply
uv run latch start emails "My mug arrived broken"
uv run latch work                                    # in its own terminal
curl http://127.0.0.1:8003                           # look if the customer got it
uv run latch waiting                                 # shows the commands, with the run's id
```

With `latch answer` you say if it happened, and the run goes on. If it didn't, Latch doesn't send it again by itself. It tells the model, and the model decides. These scripted ones just say sorry.

The agent `everything` uses all five tools in one run. Start all three services, and tell each one to lose its next reply.

## If something goes wrong

If a run has an error, for example in a tool, the worker saves it and goes on with the other runs. It tries that run again after about 1, 2, 4, 8 seconds and so on, and later if the service asks for that. If the eighth try fails too, after two to three minutes, the run has to wait for a person. `latch waiting` lists all runs that need a person, and says why.

A run that isn't finished after 50 steps is probably going in circles, so Latch stops it. It's in that list too. `latch continue` gives a run eight more tries and 50 more steps.

If nobody wants a run any more, `latch cancel` and its id end it, at any time. That takes nothing back. If something was already sent, Latch first finds out how that ended, and then the run is over. So a refund can still be paid after a cancel, but never twice.

If Postgres goes away, the worker tries to connect again every second, and carries on when it's back.

## Budgets: `thrifty`

An agent can say how much each of its runs may spend on what. This one has a pretend price for its model and a budget of 6 cents, which isn't enough to ask the model a second time:

```bash
uv run latch start thrifty "Where is order 1042?"
uv run latch work
uv run latch waiting         # says how much is left, and what to type
```

`latch continue` with `--add 0.50` gives the run 50 cents more. There can be a limit for all runs together too. It counts from the moment when you set it. If a run has its own budget with the same name, both count:

```bash
uv run latch budget refunds 1000
uv run latch budgets         # with a run's id, also that run's own
```

## Approvals: `big_refunds`

A tool can say above which amount a person has to approve it. For the mug shop's refunds, that's $50. So this one waits for you, and nothing is sent before you say yes:

```bash
uv run python -m examples.services.payments          # in its own terminal
uv run latch start big_refunds "All 20 mugs arrived broken"
uv run latch work                                    # in its own terminal
uv run latch waiting                                 # shows both commands, latch approve and latch refuse
```

The yes only counts for exactly this action. If its amount is changed after that, or the tool is, Latch doesn't send it and asks again.

## The real Claude: `helper`

This costs real money, usually one or two cents for each run, and the run's budget is 50 cents. It needs all three services and a sign-in:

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

It's Claude Sonnet, unless `CLAUDE_MODEL` says `claude-opus-5-6`. If Claude says no, or its answer is cut off, the run waits for a person. What Claude is told is saved with each run, so you can edit the agent while its runs are still going.

## Your own agent

You can do this here, or in a project of your own:

```bash
uv init --python 3.13 my-shop
cd my-shop
uv add git+https://github.com/Sashreek007/Latch
```

Latch needs a Postgres. It uses the one from the beginning of this tour, or the one in `LATCH_DATABASE_URL`, and `uv run latch migrate` creates its tables there.

An agent is a model, a list of tools and some budgets. Save this as `my_agent.py`:

```python
from latch.core.money import usd
from latch.core.steps import Answer, UseTool
from latch.models.scripted import ScriptedModel
from latch.tools.tool import tool
from latch.worker.loop import Agent


@tool(kind="read")
async def opening_hours(day: str) -> str:
    """Say when the shop is open on this day of the week."""
    return "closed" if day == "Sunday" else "10 to 18"


greeter = Agent(
    name="greeter",
    model=ScriptedModel(
        [
            UseTool(tool="opening_hours", arguments={"day": "Sunday"}),
            Answer(text="No, we're closed on Sundays."),
        ]
    ),
    tools=[opening_hours],
    budgets={"model": usd("0.10")},
    instructions="You answer questions about a small mug shop.",
)
```

Then tell Latch where it is. A worker only takes the runs of agents that it knows, and all others stay ready for another worker:

```bash
export LATCH_AGENTS=my_agent
uv run latch start greeter "Can I come on Sunday?"
uv run latch work
```

The script is for trying things out, and for tests. For a real answer, take Claude instead, and sign in like above:

```python
from latch.models.claude import Claude

model = Claude("claude-sonnet-5-6")
```

Now think about each tool that changes something: what does its service do if the same request comes twice? That's its `kind`, and [`tools.py`](support/tools.py) has one of each. If you aren't sure, take `blind`. That's the most careful one, and it only costs you a question now and then.
