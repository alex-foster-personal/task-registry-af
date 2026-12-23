# task-registry-af

task-registry-af is a small local registry that records which Codex task owns which piece of work, how its status changed and what follow-up messages were attempted. It is for people and scripts that coordinate several Codex tasks and want an exact, append-only record with a JSON CLI, an HTTP API and a simple browser page.

Started Fri 21 Aug 2026 as a private tool. This public copy was cleaned up and published, with a fresh history, on Wed 23 Dec 2026.

![A list of made-up jobs shows which agent is waiting for an answer, a second agent is refused a job that is already taken, and the recorded history refuses to be deleted.](docs/demo.svg)

It only records what you tell it. It does not start tasks, send messages or read transcripts.

## Requirements

- Linux or another Unix-like system with `ps` (procps style, with `-o lstart=`). Windows is not
  supported.
- Python 3.11 or newer.
- No third-party runtime dependencies. Installing needs `pip` and network access to fetch the
  build tool.

## Install

From a copy of this repository:

```bash
python3 -m venv .venv
.venv/bin/pip install .
. .venv/bin/activate
```

## Use

A **matter** is your own name for a piece of work. A task is identified by harness (always
`codex`), host (a label you choose) and task ID (a UUID). All values below are made up.

```bash
task-registry-af task add \
  --matter example/docs-update \
  --host example-host \
  --task-id 00000000-0000-4000-8000-000000000001 \
  --cwd /srv/example/project \
  --status active \
  --expected-stop "completed or needs_user"
```

The output includes a `registry_id`. Use it in the commands that follow.

```bash
task-registry-af task list --status active

task-registry-af observe REGISTRY_ID \
  --status needs_user --cursor turn-1 --evidence "asked which page to edit"

task-registry-af nudge record REGISTRY_ID \
  --automation-run example-run-1 \
  --route codex_app_send_message \
  --delivery-status accepted \
  --delivery-evidence "message accepted" \
  --next-check 2030-01-01T12:00:00Z

task-registry-af task show REGISTRY_ID
```

To hand the same matter to a new task, first record a terminal status (`completed`, `failed` or
`cancelled`) on the old one, then add the new task with `--source-harness codex`,
`--source-host`, `--source-task-id` and `--source-relation successor`. For a helper task working
on a different matter, use `--source-relation delegated_from`.

Command results are JSON; `--json` (before the command) makes them compact. Errors are JSON on
stderr with a nonzero exit.

### Web page and HTTP API

```bash
task-registry-af serve
```

Open `http://127.0.0.1:8765/`. Stop the server with Ctrl-C.

| Operation | CLI | HTTP |
| :--- | :--- | :--- |
| Health | `health` | `GET /api/v1/health` |
| Register task | `task add` | `POST /api/v1/tasks` |
| List tasks | `task list` | `GET /api/v1/tasks?status=...` |
| Read task and history | `task show ID` | `GET /api/v1/tasks/{registry_id}` |
| Record status | `observe ID` | `POST /api/v1/tasks/{registry_id}/observations` |
| Record nudge receipt | `nudge record ID` | `POST /api/v1/tasks/{registry_id}/nudges` |
| Inspect writer lock | `lock status` | `GET /api/v1/locks/writer` |
| Recover stale lock | `lock recover` | `POST /api/v1/locks/writer/recover` |

`init` creates the database, although any other command that needs it does so too.

### Settings

| Setting | Flag | Environment variable | Default |
| :--- | :--- | :--- | :--- |
| Database | `--db PATH` (before the command) | `TASK_REGISTRY_AF_DB` | `~/.local/share/task-registry-af/registry.sqlite3` |
| Server host | `serve --host` | `TASK_REGISTRY_AF_HOST` | `127.0.0.1` |
| Server port | `serve --port` | `TASK_REGISTRY_AF_PORT` | `8765` |

## How it works

- Data is kept in one SQLite file in WAL mode, readable only by its owner.
- Each task identity is unique, and a matter has at most one task that is not finished.
- Status changes are recorded as observations with a cursor and evidence. Observations and nudge
  receipts cannot be edited or deleted through the tool, and SQLite triggers enforce this.
- Repeating an identical nudge receipt for the same run ID returns the original. A different one
  under that ID is refused.
- Writes take a lock file (`<database>.writer.lock`) backed by an OS file lock. If a process
  dies and leaves the file behind, run `task-registry-af lock recover`. It removes the lock only
  when the owner is on this host and is no longer running.
- At startup the database schema must match exactly, or the tool refuses to use it.
- The server binds only to loopback, checks the Host and Origin headers, accepts only JSON
  writes and limits request bodies to 64 KiB.

## Test

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/ruff check .
.venv/bin/mypy src
```

## Uninstall

Delete the `.venv` folder. To remove your data as well, delete
`~/.local/share/task-registry-af/`, or the database you chose along with the files beside it
that start with its name.

## Known gaps

- Only the `codex` harness and the `codex_app_send_message` route label are accepted. The route
  is a label stored in the receipt; nothing here calls Codex.
- The HTTP server has no authentication. Other users on the same machine can reach it.
- Writers do not wait for each other. A command that meets a held lock fails and must be retried.
  Most CLI commands, including reads, take the lock briefly at startup.
- A lock left by another host name (for example after renaming the machine) or a damaged lock
  file is never removed automatically. Stop every registry process, then delete the
  `.writer.lock` file yourself.
- There are no schema migrations. A process killed during first-time setup can leave a database
  that is rejected; delete it and run `init` again.
- The web page has no status filter or lock controls, and it has no automated browser test.
- Developed for Unix-like systems; CI runs on Linux only. The tests also passed once by hand on macOS 27.
- Not published to a package index.

## Licence

Apache-2.0. Copyright 2026 Alex Foster. See `LICENSE`.
