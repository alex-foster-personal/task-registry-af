# Contributing

1. Set up: `python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'`
2. Before opening a pull request, run `.venv/bin/pytest`, `.venv/bin/ruff check .` and
   `.venv/bin/mypy src`.
3. Keep the runtime free of third-party dependencies.
4. Use made-up data in tests and examples. Never paste a real task ID, path or message.

Contributions are accepted under the Apache-2.0 licence.
