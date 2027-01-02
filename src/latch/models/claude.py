"""Claude. No other file knows its library, and what it says here is turned into our own words."""

import json
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, NamedTuple

from anthropic import APIStatusError, AsyncAnthropic
from anthropic.types import Message

from latch.core.events import MODEL, ActionPlanned, ActionSettled, Event, RunStarted
from latch.core.money import Money
from latch.core.steps import Answer, UseTool
from latch.models.model import NoAnswer, NotBilled, Reply


class Price(NamedTuple):
    """For one token, which is a word or a piece of one."""

    read: Money
    write: Money


# From https://platform.claude.com/docs/en/about-claude/pricing. It says $2 for a million tokens,
# and that's the same as 2 millionths of a dollar for one.
PRICES = {
    "claude-sonnet-5-6": Price(Money(2), Money(10)),
    "claude-opus-5-6": Price(Money(4), Money(20)),
}

# With these, Claude turned the question away and never began to answer.
TURNED_AWAY = (400, 401, 402, 403, 404, 413, 429, 529)


def one_client() -> AsyncAnthropic:
    """It finds the sign-in by itself. Latch tries again by itself, so the library must not."""
    return AsyncAnthropic(max_retries=0)


@dataclass(frozen=True)
class Claude:
    model: str
    longest: int = 4_000  # tokens that one reply may have, and what it thinks counts too
    client: AsyncAnthropic = field(default_factory=one_client)

    def __post_init__(self) -> None:
        if self.model not in PRICES:
            raise ValueError(f"No price for {self.model!r}, only for: {', '.join(PRICES)}")

    async def most_it_can_cost(self, events: Sequence[Event]) -> Money:
        """Claude counts the tokens of the question for free. The reply may be the longest one."""
        counted = await billed_or_not(self.client.messages.count_tokens(**self.question(events)))
        tokens = counted.input_tokens
        return self.price(tokens + tokens // 10, self.longest)  # the count is only an estimate

    async def ask(self, events: Sequence[Event]) -> Reply:
        """Sends the whole run, because Claude remembers nothing between two questions."""
        question = self.question(events)
        message = await billed_or_not(
            self.client.messages.create(**question, max_tokens=self.longest, stream=False)
        )
        cost = self.price(message.usage.input_tokens, message.usage.output_tokens)
        return Reply(read(message), cost, json.loads(message.to_json()))

    def price(self, tokens_in: int, tokens_out: int) -> Money:
        price = PRICES[self.model]
        return Money(tokens_in * price.read + tokens_out * price.write)

    def question(self, events: Sequence[Event]) -> dict[str, Any]:
        """What both calls need. It comes from the run, and not from today's version of the agent.

        Claude checks that nothing before its own thoughts was changed.
        """
        started = events[0]
        assert isinstance(started, RunStarted)
        return {
            "model": self.model,
            "output_config": {"effort": "medium"},
            "system": started.instructions,
            "tools": [
                {"name": t.name, "description": t.description, "input_schema": t.arguments}
                for t in started.tools
            ],
            "tool_choice": {"type": "auto", "disable_parallel_tool_use": True},
            "messages": conversation(events),
        }


def conversation(events: Sequence[Event]) -> list[dict[str, Any]]:
    """What Claude said, word for word, and what came back from the tools."""
    messages: list[dict[str, Any]] = []
    tool, use_id = "", ""
    for event in events:
        match event:
            case RunStarted(task=task):
                messages.append({"role": "user", "content": task})
            case ActionPlanned():
                tool = event.tool
            case ActionSettled(outcome="happened", reply=reply) if tool == MODEL:
                if reply is None:
                    raise ValueError("Claude can't go on with a run that another model began")
                content: Any = reply["content"]
                messages.append({"role": "assistant", "content": content})
                use_id = next((part["id"] for part in content if part["type"] == "tool_use"), "")
            case ActionSettled(outcome=outcome, result=result) if tool != MODEL:
                answer = {"type": "tool_result", "tool_use_id": use_id, "content": result}
                answer["is_error"] = outcome != "happened"
                messages.append({"role": "user", "content": [answer]})
            case _:  # tries, pauses and people. They don't matter to Claude.
                pass
    return messages


def read(message: Message) -> UseTool | Answer | NoAnswer:
    """What Claude wants to do next, in our own words."""
    text = "".join(part.text for part in message.content if part.type == "text")
    uses = [part for part in message.content if part.type == "tool_use"]
    match message.stop_reason:
        case "end_turn" if text:
            return Answer(text=text)
        case "tool_use" if len(uses) == 1 and uses[0].name != MODEL:  # that name is ours
            return UseTool.model_validate({"tool": uses[0].name, "arguments": uses[0].input})
        case "max_tokens":
            return NoAnswer("Its reply was too long, so it was cut off")
        case "refusal":
            why = message.stop_details.explanation if message.stop_details else None
            return NoAnswer(f"It refused. {why or 'It did not say why.'}")
        case reason:
            return NoAnswer(f"It stopped without an answer: {reason}")


async def billed_or_not[T](call: Awaitable[T]) -> T:
    """Says so if it's certain that an error costs nothing, and when to come back."""
    try:
        return await call
    except APIStatusError as error:
        if error.status_code not in TURNED_AWAY:  # maybe the answer was already on its way
            raise
        wait = timedelta(seconds=float(error.response.headers.get("retry-after", 0)))
        raise NotBilled(str(error), wait) from error
