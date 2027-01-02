"""A pretend payment service. It's a program of its own, so it has its own memory too.

uv run python -m examples.services.payments             start it
curl http://127.0.0.1:8001                              what it really did
curl -X POST http://127.0.0.1:8001/lose-next-reply      make a refund, but say nothing
"""

from email.message import Message
from typing import Any

from examples.services.server import Reply, Service, port

PAID_IN_CASH = {1044}


class Payments(Service):
    def __init__(self, port: int) -> None:
        super().__init__(port)
        self.replies: dict[str, tuple[dict[str, Any], Reply]] = {}  # by key, with the request

    def answer(self, headers: Message, body: dict[str, Any]) -> Reply:
        """Makes a refund. A request with a key that it knows changes nothing."""
        key = headers.get("Idempotency-Key")
        if not key:
            return 400, {"error": "There's no Idempotency-Key"}
        if key in self.replies:
            request, reply = self.replies[key]
            if request != body:
                return 422, {"error": "This key belongs to another refund"}
            print(f"Again:  order {body['order']}, so nothing happens", flush=True)
            return reply

        reply = self.refund(body["order"], body["amount"])
        self.replies[key] = body, reply
        return reply

    def refund(self, order: int, amount: str) -> Reply:
        if order in PAID_IN_CASH:
            print(f"No:     order {order} was paid in cash", flush=True)
            return 402, {"error": f"Order {order} was paid in cash"}
        refund = {"id": f"r{len(self.record) + 1}", "order": order, "amount": amount}
        self.record.append(refund)
        print(f"Refund: ${amount} for order {order}", flush=True)
        return 200, refund


if __name__ == "__main__":
    Payments(port(8001)).run()
