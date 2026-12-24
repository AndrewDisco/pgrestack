# pgrestack

Change a PostgreSQL column that views depend on, without dropping and recreating those views by hand.

[![CI](https://github.com/AndrewDisco/pgrestack/actions/workflows/ci.yml/badge.svg)](https://github.com/AndrewDisco/pgrestack/actions/workflows/ci.yml)

## The problem

You want to widen one column:

```
ALTER TABLE orders ALTER COLUMN amount TYPE bigint;

ERROR:  cannot alter type of a column used by a view or rule
DETAIL:  rule _RETURN on view order_totals depends on column "amount"
```

PostgreSQL makes you drop the view first. That view has other views on top of it, so those have to go too. Then you recreate all of them in the right order, and hopefully remember the grants, owners, comments, triggers and materialized view indexes that vanished along with them. Forget a `GRANT` and you find out in production.

The same thing happens when you drop a column, reorder the columns of a view, or swap a table for a new one.

pgrestack takes the change you wanted to make and writes the rest of the migration for you.

## Install

It is not on PyPI yet, so install it from GitHub. You need Python 3.10 or newer.

```
pipx install "pgrestack[binary] @ git+https://github.com/AndrewDisco/pgrestack"
```

Nothing gets installed in your database. It is tested against PostgreSQL 14 to 18.

## Usage

Set `DATABASE_URL`, pass `--dsn`, or use the usual `PGHOST`, `PGUSER` and friends.

**See what depends on a column**

```
$ pgrestack deps orders.amount
public.orders.amount
└── public.order_totals
    └── public.big_customers (materialized)
```

**Get the full migration script.** This only reads from the database.

```
$ pgrestack plan -c "ALTER TABLE orders ALTER COLUMN amount TYPE bigint"
```

```sql
BEGIN;
SET LOCAL lock_timeout = '5s';

-- 1. Drop the views that are in the way
DROP MATERIALIZED VIEW public.big_customers;
DROP VIEW public.order_totals;

-- 2. Your change
ALTER TABLE orders ALTER COLUMN amount TYPE bigint;

-- 3. Put everything back

-- public.order_totals
CREATE VIEW public.order_totals AS
 SELECT customer,
    sum(amount) AS total,
    max(amount) AS biggest
   FROM public.orders
  GROUP BY customer;
ALTER TABLE public.order_totals OWNER TO postgres;
GRANT SELECT ON public.order_totals TO analyst;

-- public.big_customers
CREATE MATERIALIZED VIEW public.big_customers AS
 SELECT customer,
    biggest
   FROM public.order_totals
  WHERE (total > (1000)::numeric)
WITH DATA;
CREATE UNIQUE INDEX big_customers_key ON public.big_customers USING btree (customer);
ALTER TABLE public.big_customers OWNER TO postgres;

COMMIT;
```

**Try it for real, then roll back.** This also shows how the change ripples through your views.

```
$ pgrestack check -c "ALTER TABLE orders ALTER COLUMN amount TYPE bigint"
public.order_totals.biggest: numeric -> bigint
public.big_customers.biggest: numeric -> bigint
Check passed, rolled back: 2 views recreated
```

`check` holds the same locks as the real thing while it runs, so prefer a staging copy if the database is busy.

**Run it**

```
$ pgrestack apply change.sql
```

## Examples

**Use it with Alembic, Flyway, Django or anything else that manages transactions**

```
pgrestack plan change.sql --no-transaction -o V42__widen_amount.sql
```

**Drop a column that a view selects.** The old view cannot come back as it was, so put its new definition in the change. Views on top of it are handled for you.

```sql
ALTER TABLE orders DROP COLUMN note;
CREATE VIEW notes AS SELECT id FROM orders;
```

**Change a view in ways `CREATE OR REPLACE VIEW` refuses,** such as removing, renaming or reordering columns. Write the new definition and run it through pgrestack. The owner, table level grants, comment, triggers and indexes carry over.

**Swap in a rebuilt table**

```sql
DROP TABLE orders;
ALTER TABLE orders_new RENAME TO orders;
```

**Changes pgrestack cannot see,** for example inside a `DO` block or a function. Name what they touch:

```
pgrestack apply change.sql --on public.orders.amount
```

**Big materialized views.** `--no-data` creates them empty and refreshes them after the commit, so the locks are short. They cannot be queried until their refresh is done.

## What is preserved

| | Views | Materialized views |
|---|---|---|
| Definition, options such as `security_invoker` | yes | yes |
| Owner, grants, column grants, grant options | yes | yes |
| Comments on the view and its columns | yes | yes |
| Triggers, extra rules, column defaults | yes | n/a |
| Indexes, clustering, tablespace, access method | n/a | yes |
| Extended statistics, statistics targets, populated or not | n/a | yes |

`check` and `apply` take a snapshot of all this before the change and compare it afterwards. If anything is different, the transaction is rolled back and you are told what would have been lost.

A few more things it takes care of:

- Only views that use the changed column are touched, not every view on the table.
- Views on partitions and child tables are found when you change the parent.
- Default privileges do not sneak extra access onto a recreated view.
- It never uses `CASCADE`. If something unexpected depends on a view, the script fails instead of deleting it.

## Limits

- Functions, policies and tables that depend on a view being dropped are not recreated yet. pgrestack lists them and stops before changing anything.
- Security labels, per column storage settings and the original grantor of a privilege are not preserved.
- Views that belong to an extension are refused.
- Views are recreated from the definition PostgreSQL stores, so your original formatting and SQL comments are lost, the same as with `pg_dump`.
- The script from `plan` is a snapshot. Generate it again if the views change before you run it, and run it against a schema that matches the one you planned on.
- Names in your change are looked up with the connection's `search_path`. Schema-qualified names are safest.

## How it compares

The usual answer is a set of PL/pgSQL functions such as [this gist](https://gist.github.com/mateuszwenus/11187288) or its extended version, [pg-deps-management](https://github.com/rvkulikov/pg-deps-management). They work well if you are happy to install functions and a table in your database and call them before and after each change. pgrestack runs from outside, works per column, gives you a plain SQL file to review, and checks the result.

## Roadmap

- Recreate functions and policies that depend on the views
- Generate the matching rollback script
- Skip the drop when `CREATE OR REPLACE VIEW` would have worked
- Alembic and Django helpers

If one of these matters to you, or a view comes back wrong, please open an issue.

## Development

```
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
docker run -d --name pgrestack-test -e POSTGRES_PASSWORD=test -p 5433:5432 postgres:17-alpine
export PGRESTACK_TEST_DSN=postgresql://postgres:test@localhost:5433/postgres
pytest
```

The tests create a throwaway database each, plus three roles (`pgr_owner`, `pgr_reader`, `Pgr Writer`) that stay behind. Without `PGRESTACK_TEST_DSN` only the scanner tests run.

## License

MIT
