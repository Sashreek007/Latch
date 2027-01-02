"""A database that nobody else uses. Latch's own one stays as it is."""

import os
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from psycopg import Connection
from psycopg.sql import SQL, Identifier

from latch.store.database import LOCAL


@contextmanager
def own_database(what_for: str) -> Generator[str]:
    """A new, empty database, and its address as a URL. It's gone afterwards."""
    server = os.environ.get("LATCH_DATABASE_URL") or LOCAL
    name = f"latch_{what_for}_{uuid4().hex}"
    with Connection[Any].connect(server, autocommit=True) as outside:
        outside.execute(SQL("CREATE DATABASE {}").format(Identifier(name)))
        try:
            yield urlsplit(server)._replace(path=f"/{name}").geturl()
        finally:
            outside.execute(SQL("DROP DATABASE {} WITH (FORCE)").format(Identifier(name)))
