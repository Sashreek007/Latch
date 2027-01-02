"""A pretend warehouse. It takes no key, so if you ask twice, it ships two mugs.

But it writes your own reference on the parcel, and you can ask what it shipped for that.

uv run python -m examples.services.warehouse            start it
curl http://127.0.0.1:8002                              what it really shipped
curl -X POST http://127.0.0.1:8002/lose-next-reply      ship a mug, but say nothing
curl -X POST http://127.0.0.1:8002/delay-next-request   the next request arrives 30 seconds late
"""

from email.message import Message
from typing import Any

from examples.services.server import Reply, Service

SOLD_OUT = {1044}


class Warehouse(Service):
    def __init__(self, port: int = 8002) -> None:
        super().__init__(port)

    def answer(self, headers: Message, body: dict[str, Any]) -> Reply:
        """Ships a new mug for an order."""
        order, reference = body["order"], body["reference"]
        if order in SOLD_OUT:
            print(f"No:     the mug of order {order} is sold out", flush=True)
            return 422, {"error": f"The mug of order {order} is sold out"}
        parcel = {"id": f"p{len(self.record) + 1}", "order": order, "reference": reference}
        self.record.append(parcel)
        print(f"Parcel: a new mug for order {order}", flush=True)
        return 200, parcel


if __name__ == "__main__":
    Warehouse().run()
