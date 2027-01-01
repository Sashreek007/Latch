# Latch

Latch runs AI agents that survive crashes without doing the same thing twice.

It's being rebuilt in Python. So far it can run one small example agent, with a model that follows a script. The first version, in TypeScript, is saved under the tag [`typescript-version`](https://github.com/Sashreek007/Latch/tree/typescript-version).

## Try it

You need [uv](https://docs.astral.sh/uv/), which installs Python and the libraries by itself, and [Docker](https://docs.docker.com/get-started/get-docker/) for the database.

```bash
docker compose up --wait   # start Postgres
uv run latch migrate       # create the tables
uv run latch start support "Where is order 1042?"
uv run latch work          # press Ctrl-C halfway, then type it again
```

`latch work` keeps looking for runs until you press Ctrl-C. Then it gives its run back, and another worker can carry on right away. If a worker crashes, that takes up to 30 seconds.

If a run has an error, for example in a tool, the worker prints it and goes on with the other runs. It tries that run again after a minute. If Postgres goes away, the worker tries to connect again every second, and carries on when it's back.

A run that isn't finished after 50 steps is probably going in circles, so Latch stops it. `latch runs` lists it as stopped, and `latch show` says why.

`uv run latch runs` lists all runs and where each one is. `uv run latch show` and a run's id prints everything that happened in it.

## Working on it

```bash
scripts/check.sh           # check the style, the types and which folder uses which
uv run pytest              # run the tests
```

## License

MIT. See [LICENSE](LICENSE).
