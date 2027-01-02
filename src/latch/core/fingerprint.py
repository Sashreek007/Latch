"""A short code for one exact action, so that a person's yes can't count for another one."""

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from pydantic_core import to_jsonable_python


def fingerprint(tool: str, arguments: Mapping[str, Any]) -> str:
    """The same for the same action, in every process. Change one digit, and it's different.

    The keys are sorted, because Postgres gives them back in its own order.
    """
    text = json.dumps([tool, arguments], sort_keys=True, default=to_jsonable_python)
    return hashlib.sha256(text.encode()).hexdigest()
