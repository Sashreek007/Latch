"""Creates Latch's tables, and changes them when Latch needs something new.

Never change a file that has already run somewhere. Add one with the next number.
"""

from pathlib import Path

from psycopg import AsyncConnection

FILES = Path(__file__).parent / "migrations"


async def migrate(connection: AsyncConnection) -> list[str]:
    """Runs the files that haven't run yet, all of them or none, and returns their names."""
    async with connection.transaction():
        await connection.execute("CREATE TABLE IF NOT EXISTS migrations (name text PRIMARY KEY)")
        new = await new_files(connection)
        for file in new:
            await connection.execute(file.read_bytes())
            await connection.execute("INSERT INTO migrations (name) VALUES (%s)", [file.name])

    return [file.name for file in new]


async def new_files(connection: AsyncConnection) -> list[Path]:
    """The files that haven't run yet, in their order."""
    cursor = await connection.execute("SELECT name FROM migrations")
    done = {name for (name,) in await cursor.fetchall()}
    return [file for file in sorted(FILES.glob("*.sql")) if file.name not in done]
