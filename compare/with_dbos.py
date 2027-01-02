"""The agent in DBOS, as a workflow with steps. It's built like its documentation says.

"Steps should be idempotent, meaning it should be safe to retry them multiple times."
https://docs.dbos.dev/architecture

- The key is made from the workflow's and the step's id, so it's the same one after a crash.
- A service that takes no key is asked first if it has done the work already.
- After a crash, `DBOS.launch()` goes on with each workflow that isn't finished.
"""

import os
import sys
from typing import cast

from dbos import DBOS, SetWorkflowID

from compare import shop


@DBOS.step()
def ask_model(task: shop.Task, results: list[str]) -> shop.Task | None:
    return shop.ask_model(task, results)


@DBOS.step(retries_allowed=True, max_attempts=4)
def use_tool(task: shop.Task, order: int) -> str:
    key = f"{DBOS.workflow_id}-{DBOS.step_id}"
    match task:
        case "refund":
            return shop.refund(key, order)
        case "parcel":
            return shop.find_parcel(key) or shop.ship(key, order)
        case "email":
            return shop.send_email(order)


@DBOS.workflow()
def agent(task: shop.Task, order: int) -> None:
    results: list[str] = []
    while (wish := ask_model(task, results)) is not None:
        results.append(use_tool(wish, order))


def main(task: shop.Task, order: int) -> None:
    DBOS(
        config={
            "name": "mug-shop",
            "application_version": "1",
            "system_database_url": os.environ["LATCH_DATABASE_URL"],
        }
    )
    DBOS.launch()
    with SetWorkflowID(str(order)):  # a second start with the same id doesn't run it twice
        handle = DBOS.start_workflow(agent, task, order)
    handle.get_result()
    DBOS.destroy()


if __name__ == "__main__":
    main(cast(shop.Task, sys.argv[1]), int(sys.argv[2]))
