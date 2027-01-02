"""A pretend email service. It takes no key, and no program can ask it what it has sent.

Only you can look at its record, like a person who looks into the customer's inbox.

uv run python -m examples.services.emails               start it
curl http://127.0.0.1:8003                              what it really sent
curl -X POST http://127.0.0.1:8003/lose-next-reply      send an email, but say nothing
"""

from email.message import Message
from typing import Any

from examples.services.server import Reply, Service

NO_ADDRESS = {1044}


class Emails(Service):
    def __init__(self, port: int = 8003) -> None:
        super().__init__(port)

    def answer(self, headers: Message, body: dict[str, Any]) -> Reply:
        """Sends an email to the customer of an order."""
        order, text = body["order"], body["text"]
        if order in NO_ADDRESS:
            print(f"No:     nobody knows the address for order {order}", flush=True)
            return 422, {"error": f"Nobody knows the customer's address for order {order}"}
        email = {"id": f"e{len(self.record) + 1}", "order": order, "text": text}
        self.record.append(email)
        print(f"Email:  to the customer of order {order}", flush=True)
        return 200, email


if __name__ == "__main__":
    Emails().run()
