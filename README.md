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

PostgreSQL makes you drop the view first. That view has other views on top of it, so those have to go too. Functions that return rows of those views and policies that read them are in the way as well. Then you recreate all of them in the right order, and hopefully remember the grants, owners, comments, triggers and materialized view indexes that vanished along with them. Forget a `GRANT` and you find out in production.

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

-- 1. Drop what is in the way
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

**Functions and policies on top of the views** need nothing extra. They are dropped first and put back in dependency order, also when they are chained, such as a view that calls a function that reads another view.

```
$ pgrestack deps orders.amount
public.orders.amount
└── public.order_totals
    ├── has_orders ON public.invoices (policy)
    └── public.top_customers() (function)
```

## What is preserved

| | Views | Materialized views |
|---|---|---|
| Definition, options such as `security_invoker` | yes | yes |
| Owner, grants, column grants, grant options | yes | yes |
| Comments on the view and its columns | yes | yes |
| Triggers, extra rules, column defaults | yes | n/a |
| Indexes, clustering, tablespace, access method | n/a | yes |
| Extended statistics, statistics targets, populated or not | n/a | yes |

| | Functions and procedures | Policies |
|---|---|---|
| Definition | yes, with all options and `SET` clauses | yes, with command, roles and permissive or restrictive |
| Owner, grants, grant options | yes | n/a |
| Comment | yes | yes |
| `DEPENDS ON EXTENSION` | yes | n/a |

`check` and `apply` take a snapshot of all this before the change and compare it afterwards. If anything is different, the transaction is rolled back and you are told what would have been lost.

A few more things it takes care of:

- Only views that use the changed column are touched, not every view on the table. The same goes for the functions and policies on top of them.
- Views on partitions and child tables are found when you change the parent.
- Default privileges do not sneak extra access onto a recreated view or function.
- Materialized views are filled last, once the policies and functions they may rely on are back.
- It never uses `CASCADE`. If something unexpected depends on a view, the script fails instead of deleting it.

## Limits

- Tables, column defaults, constraints, aggregates, operators and anything else that depends on a view or function being dropped is not recreated. pgrestack lists these objects and stops before changing anything. The same goes for functions that call each other in a circle.
- Functions and policies are only handled when they depend on a view that is being recreated. If they use the changed table directly you get a warning, and your change has to deal with them.
- PostgreSQL does not track what is inside a function body written as a string, which includes all of PL/pgSQL. Such a function is recreated if its arguments or result use the row type of a view. Otherwise it is left alone, and nothing checks that its body still works after the change.
- A change cannot drop or redefine a function or policy that pgrestack has to recreate. Do that in a separate step.
- Recreating a policy locks its table until the transaction ends.
- Security labels, per column storage settings and the original grantor of a privilege are not preserved.
- Views and functions that belong to an extension are refused.
- Views, policies and `BEGIN ATOMIC` functions are recreated from the definition PostgreSQL stores, so your original formatting and SQL comments are lost, the same as with `pg_dump`.
- The script from `plan` is a snapshot. Generate it again if the views, functions or policies change before you run it, and run it against a schema that matches the one you planned on.
- Names in your change are looked up with the connection's `search_path`. Schema-qualified names are safest.

## How it compares

The usual answer is a set of PL/pgSQL functions such as [this gist](https://gist.github.com/mateuszwenus/11187288) or its extended version, [pg-deps-management](https://github.com/rvkulikov/pg-deps-management). They work well if you are happy to install functions and a table in your database and call them before and after each change. pgrestack runs from outside, works per column, gives you a plain SQL file to review, and checks the result.

## Roadmap

- Generate the matching rollback script
- Skip the drop when `CREATE OR REPLACE VIEW` would have worked
- Alembic and Django helpers

If one of these matters to you, or something comes back wrong, please open an issue. Past changes are in the [changelog](CHANGELOG.md).

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md) for the setup and how to run the tests, and [SECURITY.md](SECURITY.md) for reporting a security problem.

## License

MIT
