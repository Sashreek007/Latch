# Latch

Latch runs AI agents that survive crashes without doing the same thing twice.

It's being rebuilt in Python, and it can't run an agent yet. The first version, in TypeScript, is saved under the tag [`typescript-version`](https://github.com/Sashreek007/Latch/tree/typescript-version).

## Working on it

You need [uv](https://docs.astral.sh/uv/), which installs Python and the libraries by itself, and [Docker](https://docs.docker.com/get-started/get-docker/) for the database.

```bash
docker compose up --wait   # start Postgres
uv run latch migrate       # create the tables
scripts/check.sh           # check the style, the types and which folder uses which
uv run pytest              # run the tests
```

## License

MIT. See [LICENSE](LICENSE).
