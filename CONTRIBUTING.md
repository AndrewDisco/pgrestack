# Contributing

Bug reports and pull requests are welcome. For anything bigger than a small fix, please open an issue first so we can agree on the approach.

## Reporting a bug

The most useful report is a short SQL script that creates the tables and views, plus the change you ran. Please add the output of pgrestack, your PostgreSQL version and `pgrestack --version`. Remove passwords and private data first.

## Setup

You need Python 3.10 or newer and a PostgreSQL server you can throw away. Docker is the easiest way to get one.

```
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
docker run -d --name pgrestack-test -e POSTGRES_PASSWORD=test -p 5433:5432 postgres:17-alpine
export PGRESTACK_TEST_DSN=postgresql://postgres:test@localhost:5433/postgres
pytest
```

The tests need a superuser. They create a throwaway database each, plus three roles (`pgr_owner`, `pgr_reader`, `Pgr Writer`) that stay behind, so do not point them at a server you care about. Without `PGRESTACK_TEST_DSN` only the scanner tests run.

## Before you open a pull request

```
ruff check . && ruff format .
pytest
```

- Add a test for every change in behavior. Tests run against a real server, not mocks.
- If pgrestack learns to preserve something new, add it to the comparison in `runner.py` as well, so that losing it causes a rollback.
- Update the README if you change what is supported, and add a line to `CHANGELOG.md`.

CI runs the tests on PostgreSQL 14 to 18.

## Where things are

| File | What it does |
|---|---|
| `sqlscan.py` | Finds what a change script touches |
| `catalog.py` | Reads dependencies and metadata from PostgreSQL |
| `plan.py` | Turns that into an ordered list of statements |
| `runner.py` | Runs a plan and compares the result with the snapshot |
| `render.py` | Prints scripts and dependency trees |
