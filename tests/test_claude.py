import json
import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any

import httpx2
import pytest
from anthropic import APIConnectionError, AsyncAnthropic, InternalServerError
from psycopg import AsyncConnection

from latch.core.events import (
    MODEL,
    ActionPlanned,
    ActionSent,
    ActionSettled,
    ActionUnsure,
    Event,
    PersonDecided,
    RunFinished,
    RunStarted,
    RunWaiting,
    ToolDescription,
)
from latch.core.money import NOTHING, Money, usd
from latch.core.steps import Answer, UseTool
from latch.models.claude import Claude
from latch.models.model import NoAnswer, NotBilled
from latch.store.runs import history, start
from latch.tools.tool import tool
from latch.worker.loop import Agent
from tests.helpers import NOON, PretendClock, finish

SONNET = "claude-sonnet-5-6"
KEY = "sk-ant-nobody-may-see-this"
THOUGHT = {"type": "thinking", "thinking": "", "signature": "Eq4BCkYIBxgC"}
LOOK_UP = {"type": "tool_use", "id": "toolu_1", "name": "look_up", "input": {"order": 1042}}
NOTE = {"type": "tool_use", "id": "toolu_2", "name": "note", "input": {"text": "Broken"}}
DONE = {"type": "text", "text": "You get a new one."}


def message(*content: dict[str, Any], stop: str = "tool_use", **more: Any) -> dict[str, Any]:
    """What Claude sends back. It has read 500 tokens and written 40."""
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": SONNET,
        "content": list(content),
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 500, "output_tokens": 40},
        **more,
    }


class PretendClaude:
    """Answers from a list, like the real one would over the network."""

    def __init__(self, *replies: dict[str, Any] | httpx2.Response | Exception) -> None:
        self.replies = list(replies)
        self.counted: list[dict[str, Any]] = []
        self.asked: list[dict[str, Any]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        if request.url.path.endswith("/count_tokens"):
            self.counted.append(body)
            return httpx2.Response(200, json={"input_tokens": 500})
        self.asked.append(body)
        match self.replies.pop(0):
            case Exception() as error:
                raise error
            case httpx2.Response() as reply:
                return reply
            case reply:
                return httpx2.Response(200, json=reply)


def claude(answers: Callable[[httpx2.Request], httpx2.Response]) -> Claude:
    web = httpx2.AsyncClient(transport=httpx2.MockTransport(answers))
    return Claude(SONNET, client=AsyncAnthropic(api_key=KEY, max_retries=0, http_client=web))


def error(status: int, **headers: str) -> httpx2.Response:
    body = {"type": "error", "error": {"type": "some_error", "message": "Not now"}}
    return httpx2.Response(status, json=body, headers=headers)


STARTED = RunStarted(
    agent="support",
    task="My mug is broken",
    instructions="Be kind",
    tools=[ToolDescription(name="look_up", description="Look", arguments={"type": "object"})],
)


def asked(action_id: str, *content: dict[str, Any]) -> list[Event]:
    """Claude was asked, and this was its reply."""
    return [
        ActionPlanned(action_id=action_id, tool=MODEL, arguments={}),
        ActionSent(action_id=action_id),
        ActionSettled(
            action_id=action_id, outcome="happened", result="...", reply=message(*content)
        ),
    ]


async def test_sends_the_whole_run() -> None:
    pretend = PretendClaude(message(DONE, stop="end_turn"))
    events = [
        STARTED,
        *asked("a1", THOUGHT, LOOK_UP),
        ActionPlanned(action_id="a2", tool="look_up", arguments={"order": 1042}),
        ActionSent(action_id="a2"),
        ActionUnsure(action_id="a2", reason="No answer"),
        ActionSent(action_id="a2"),
        ActionSettled(action_id="a2", outcome="happened", result="One blue mug"),
        *asked("a3", NOTE),
        ActionPlanned(action_id="a4", tool="note", arguments={"text": "Broken"}),
        ActionSettled(action_id="a4", outcome="refused", result="No more paper"),
        ActionPlanned(action_id="a5", tool=MODEL, arguments={}),
    ]
    model = claude(pretend)
    await model.most_it_can_cost(events)
    await model.ask(events)

    [question] = pretend.asked
    assert question.pop("max_tokens") == 4_000
    assert question.pop("stream") is False
    assert pretend.counted == [question]
    assert question == {
        "model": SONNET,
        "output_config": {"effort": "medium"},
        "system": "Be kind",
        "tools": [{"name": "look_up", "description": "Look", "input_schema": {"type": "object"}}],
        "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
        "messages": [
            {"role": "user", "content": "My mug is broken"},
            {"role": "assistant", "content": [THOUGHT, LOOK_UP]},
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_1",
                        "content": "One blue mug",
                        "is_error": False,
                    }
                ],
            },
            {"role": "assistant", "content": [NOTE]},
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_2",
                        "content": "No more paper",
                        "is_error": True,
                    }
                ],
            },
        ],
    }


async def test_a_reply_without_an_answer_is_not_sent_back() -> None:
    pretend = PretendClaude(message(DONE, stop="end_turn"))
    half = message({"type": "text", "text": "You g"}, stop="max_tokens")
    events = [
        STARTED,
        ActionPlanned(action_id="a1", tool=MODEL, arguments={}),
        ActionSettled(action_id="a1", outcome="refused", result="Too long", reply=half),
        RunWaiting(reason="Too long"),
        PersonDecided(decision="go_on"),
        ActionPlanned(action_id="a2", tool=MODEL, arguments={}),
    ]
    await claude(pretend).ask(events)
    assert pretend.asked[0]["messages"] == [{"role": "user", "content": "My mug is broken"}]


async def test_cannot_go_on_after_another_model() -> None:
    script = ActionSettled(action_id="a1", outcome="happened", result="...")
    events = [STARTED, ActionPlanned(action_id="a1", tool=MODEL, arguments={}), script]
    with pytest.raises(ValueError, match="another model began"):
        await claude(PretendClaude()).ask(events)


@pytest.mark.parametrize(
    "reply, step",
    [
        (
            message(THOUGHT, LOOK_UP),
            UseTool(tool="look_up", arguments={"order": 1042}),
        ),
        (
            message(THOUGHT, DONE, {"type": "text", "text": " Bye"}, stop="end_turn"),
            Answer(text="You get a new one. Bye"),
        ),
        (message(THOUGHT, stop="end_turn"), NoAnswer("It stopped without an answer: end_turn")),
        (
            message(DONE, stop="max_tokens"),
            NoAnswer("Its reply was too long, so it was cut off"),
        ),
        (  # the tool isn't used, because the end of its arguments may be missing
            message(LOOK_UP, stop="max_tokens"),
            NoAnswer("Its reply was too long, so it was cut off"),
        ),
        (message(stop="refusal"), NoAnswer("It refused. It did not say why.")),
        (
            message(
                stop="refusal",
                stop_details={"type": "refusal", "category": "cyber", "explanation": "Too risky"},
            ),
            NoAnswer("It refused. Too risky"),
        ),
        (message(LOOK_UP, NOTE), NoAnswer("It stopped without an answer: tool_use")),
        (message(LOOK_UP | {"name": "model"}), NoAnswer("It stopped without an answer: tool_use")),
        (message(stop="something_new"), NoAnswer("It stopped without an answer: something_new")),
    ],
)
async def test_understands_the_reply(
    reply: dict[str, Any], step: UseTool | Answer | NoAnswer
) -> None:
    understood = await claude(PretendClaude(reply)).ask([STARTED])
    assert understood.step == step
    assert understood.whole == reply


@pytest.mark.parametrize("name, read, write", [(SONNET, 2, 10), ("claude-opus-5-6", 4, 20)])
async def test_knows_the_price(name: str, read: int, write: int) -> None:
    model = replace(claude(PretendClaude(message(DONE, stop="end_turn"))), model=name, longest=300)
    most = await model.most_it_can_cost([STARTED])
    assert most == 550 * read + 300 * write  # the real number of tokens may be a bit higher
    assert (await model.ask([STARTED])).cost == 500 * read + 40 * write


def test_a_million_tokens_cost_what_the_price_list_says() -> None:
    assert Claude(SONNET, client=AsyncAnthropic(api_key=KEY)).price(1_000_000, 0) == usd("2")
    assert Claude(SONNET, client=AsyncAnthropic(api_key=KEY)).price(0, 1_000_000) == usd("10")


def test_only_latch_tries_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    assert Claude(SONNET).client.max_retries == 0  # or it would pay twice, and count it once


def test_does_not_start_without_a_price() -> None:
    with pytest.raises(ValueError, match="No price for 'claude-nobody', only for: claude-sonnet"):
        Claude("claude-nobody")


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 413, 429, 529])
async def test_is_not_billed_if_claude_turned_it_away(status: int) -> None:
    pretend = PretendClaude(error(status), error(status, **{"retry-after": "7"}))
    model = claude(pretend)
    for wait in (0, 7):
        with pytest.raises(NotBilled, match="Not now") as problem:
            await model.ask([STARTED])
        assert problem.value.wait == timedelta(seconds=wait)
    assert len(pretend.asked) == 2  # the library didn't try again by itself


async def test_may_be_billed_after_any_other_error() -> None:
    lost = httpx2.ReadError("The line went dead")
    pretend = PretendClaude(error(500), error(504), lost)
    model = claude(pretend)
    for kind in (InternalServerError, InternalServerError, APIConnectionError):
        with pytest.raises(kind):
            await model.ask([STARTED])
    assert len(pretend.asked) == 3


async def test_comes_back_later_if_it_cannot_even_count() -> None:
    model = claude(lambda request: error(429, **{"retry-after": "7"}))
    with pytest.raises(NotBilled) as problem:
        await model.most_it_can_cost([STARTED])
    assert problem.value.wait == timedelta(seconds=7)


@tool(kind="read")
async def look_up(order: int) -> str:
    """Say what was ordered."""
    return f"Order {order} is one blue mug"


async def test_a_run_from_start_to_end(database: AsyncConnection) -> None:
    first = message(THOUGHT, LOOK_UP)
    pretend = PretendClaude(*[first] * 2, *[message(DONE, stop="end_turn")] * 2)
    before = Agent("support", claude(pretend), [look_up], {MODEL: usd("0.10")}, "Be kind")
    run_ids = [await start(database, before.new_run(task), NOON) for task in ("One", "Two")]

    # Somebody edits the agent before the worker takes the runs.
    today = replace(before, tools=[replace(look_up, description="New")], instructions="Be quick")
    await finish(database, PretendClock(), today)

    for run_id in run_ids:
        events = await history(database, run_id)
        assert events[-1] == RunFinished(answer="You get a new one.")
        settled = [e for e in events if isinstance(e, ActionSettled)]
        assert [e.reply for e in settled] == [first, None, message(DONE, stop="end_turn")]
        assert [e.cost for e in settled] == [Money(1_400), None, Money(1_400)]
        sent = [e for e in events if isinstance(e, ActionSent) and e.hold]
        assert [e.hold.amount for e in sent if e.hold] == [Money(550 * 2 + 4_000 * 10)] * 2
    for question in pretend.asked:
        assert question["system"] == "Be kind"
        assert question["tools"][0]["description"] == "Say what was ordered."
    for question in pretend.asked[2:]:
        assert question["messages"][1]["content"] == [THOUGHT, LOOK_UP]
        assert question["messages"][2]["content"][0]["content"] == "Order 1042 is one blue mug"


async def test_nobody_sees_the_key(
    database: AsyncConnection, caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.DEBUG)
    pretend = PretendClaude(error(401), error(500), message(DONE, stop="end_turn"))
    agent = Agent("support", claude(pretend), [], {MODEL: usd("0.10")})
    run_id = await start(database, agent.new_run("Help"), NOON)
    clock = PretendClock()
    for _ in range(3):  # after an error, the run sleeps for a few seconds
        await finish(database, clock, agent)
        clock.advance(10)

    events = await history(database, run_id)
    assert events[-1] == RunFinished(answer="You get a new one.")
    unsure = [e for e in events if isinstance(e, ActionUnsure)]
    assert [e.cost for e in unsure] == [NOTHING, None]  # only the second one may be billed
    printed = capfd.readouterr()
    for text in (str(events), caplog.text, printed.out, printed.err):
        assert KEY not in text
