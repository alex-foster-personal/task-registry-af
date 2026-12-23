# Notes for coding agents

Python 3.11+, standard library only at runtime.

- `src/task_registry_af/store.py`: all validation and SQLite behaviour. Adapters stay thin.
- `cli.py`: JSON on stdout, structured errors on stderr, nonzero exit.
- `server.py`: loopback-only HTTP API and static files. `apps_static/` talks only to the API.
- `writer_lock.py`: single-writer lock. Recovery removes only a proven stale same-host lock.
  Do not add timeouts or age-based deletion.

Rules: observations and nudge receipts are append-only. SQLite triggers enforce the invariants
as well as the store. Startup rejects any schema that differs from `SCHEMA_SQL`, and there is no
migration, so a schema change needs a new `SCHEMA_VERSION` and a note in the README.

Check with `.venv/bin/pytest`, `.venv/bin/ruff check .`, `.venv/bin/mypy src`. Use a temporary
database (`--db`) when trying things by hand. Test data must be made up.
