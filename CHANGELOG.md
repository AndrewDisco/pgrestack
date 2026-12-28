# Changelog

Versions follow [semantic versioning](https://semver.org). Before 1.0, minor versions may change behavior.

## 0.1.0 - 2026-12-28

First tagged release.

- `deps` shows what depends on a table, view or column.
- `plan` prints the full migration script for a change without touching the database.
- `check` runs the change for real and rolls it back, `apply` commits it.
- Views and materialized views are recreated in dependency order with their owner, grants, comments, triggers, rules, indexes and statistics.
- Functions, procedures and row level security policies that depend on those views are recreated too, with their owner, grants and comments.
- `check` and `apply` compare everything with a snapshot from before the change and roll back if something is missing or different.
- `--no-data` creates materialized views empty and refreshes them after the commit.
- `--on` names tables and columns for changes that cannot be seen in the script.
- Tested against PostgreSQL 14 to 18.
