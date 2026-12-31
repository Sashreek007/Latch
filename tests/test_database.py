from psycopg import AsyncConnection


async def test_saves_a_row_and_reads_it_back(connection: AsyncConnection) -> None:
    await connection.execute("CREATE TABLE items (name text)")
    await connection.execute("INSERT INTO items (name) VALUES (%s)", ["mug"])

    cursor = await connection.execute("SELECT name FROM items")

    assert await cursor.fetchone() == ("mug",)
