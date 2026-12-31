# Latch

Latch runs AI agents that survive crashes without doing the same thing twice.

It's being rebuilt in Python. So far there's one command, `uv run latch --version`. The first version, in TypeScript, is saved under the tag [`typescript-version`](https://github.com/Sashreek007/Latch/tree/typescript-version).

## Working on it

You need [uv](https://docs.astral.sh/uv/). It installs Python and the libraries by itself.

```bash
scripts/check.sh
```

This checks the style, the types and which folder uses which.

## License

MIT. See [LICENSE](LICENSE).
