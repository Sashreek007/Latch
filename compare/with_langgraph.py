"""The agent in LangGraph, with its Postgres checkpointer. It's built like its documentation says.

A node that was interrupted runs again from its start, so each side effect has to be safe to repeat.
https://docs.langchain.com/oss/python/langgraph/fault-tolerance#retry-boundaries-and-idempotency

- The key is made in the node before, because it has to be saved before it's used. That only works
  if each checkpoint is written before the next node starts, which is `durability="sync"`.
- A service that takes no key is asked first if it has done the work already.
- After a crash, `invoke(None, config)` goes on from the last checkpoint.
"""

# LangGraph's own types have holes.
# pyright: reportUnknownMemberType=false, reportMissingTypeStubs=false

import operator
import os
import sys
from typing import Annotated, TypedDict, cast
from uuid import uuid4

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy

from compare import shop


class State(TypedDict):
    task: shop.Task
    order: int
    wish: shop.Task | None  # what the model wants to do next
    key: str  # for exactly that
    results: Annotated[list[str], operator.add]


def ask_model(state: State) -> dict[str, object]:
    return {"wish": shop.ask_model(state["task"], state["results"]), "key": str(uuid4())}


def use_tool(state: State) -> dict[str, object]:
    key, order = state["key"], state["order"]
    match state["wish"]:
        case "refund":
            result = shop.refund(key, order)
        case "parcel":
            result = shop.find_parcel(key) or shop.ship(key, order)
        case "email":
            result = shop.send_email(order)
        case None:
            raise ValueError("There's nothing to do")
    return {"results": [result]}


def what_next(state: State) -> str:
    return END if state["wish"] is None else "use_tool"


def main(task: shop.Task, order: int) -> None:
    graph = StateGraph(State)
    graph.add_node("ask_model", ask_model)
    graph.add_node("use_tool", use_tool, retry_policy=RetryPolicy(max_attempts=4))
    graph.add_edge(START, "ask_model")
    graph.add_conditional_edges("ask_model", what_next, ["use_tool", END])
    graph.add_edge("use_tool", "ask_model")

    with PostgresSaver.from_conn_string(os.environ["LATCH_DATABASE_URL"]) as saver:
        saver.setup()
        agent = graph.compile(checkpointer=saver)
        config: RunnableConfig = {"configurable": {"thread_id": str(order)}}
        begun = agent.get_state(config).next
        new = State(task=task, order=order, wish=None, key="", results=[])
        agent.invoke(None if begun else new, config, durability="sync")


if __name__ == "__main__":
    main(cast(shop.Task, sys.argv[1]), int(sys.argv[2]))
