"""End to end tests against a real server, through the command line entry point."""

import psycopg
import pytest

from pgrestack import catalog, runner
from pgrestack.cli import main

SHOP = """
    CREATE TABLE orders (id int PRIMARY KEY, customer varchar(20), amount numeric(10,2), note text);
    INSERT INTO orders VALUES (1, 'ann', 10.50, 'x'), (2, 'bob', 20, 'y');
    CREATE VIEW order_totals AS
        SELECT customer, sum(amount) AS total, max(amount) AS biggest FROM orders GROUP BY customer;
    CREATE VIEW notes AS SELECT id, note FROM orders;
    CREATE MATERIALIZED VIEW big_customers AS
        SELECT customer, biggest FROM order_totals WHERE total > 5;
    CREATE VIEW report AS
        SELECT t.customer, t.total, b.biggest
        FROM order_totals t JOIN big_customers b USING (customer);
"""
RETYPE = "ALTER TABLE orders ALTER COLUMN amount TYPE numeric(14,4)"


def snapshot(db):
    """Fingerprints of all views, keyed by name."""
    with db.transaction(), catalog.empty_search_path(db):
        oids = [
            r[0]
            for r in db.execute(
                "SELECT oid FROM pg_class WHERE relkind IN ('v','m') "
                "AND relnamespace NOT IN ('pg_catalog'::regnamespace, "
                "'information_schema'::regnamespace)"
            )
        ]
        views = catalog.load_views(db, oids).values()
    return {v.name: runner._fingerprint(v) for v in views}


def oid(db, name):
    return db.execute("SELECT %s::regclass::oid", (name,)).fetchone()[0]


def column_type(db, relation, column):
    return db.execute(
        "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
        "WHERE attrelid = %s::regclass AND attname = %s",
        (relation, column),
    ).fetchone()[0]


def test_postgres_refuses_without_us(db):
    db.execute(SHOP)
    with pytest.raises(psycopg.errors.FeatureNotSupported):
        db.execute(RETYPE)


def test_apply_retypes_column_under_a_stack_of_views(db, dsn, capsys):
    db.execute(SHOP)
    before = snapshot(db)
    notes = oid(db, "notes")

    assert main(["apply", "-d", dsn, "-c", RETYPE]) == 0

    assert column_type(db, "orders", "amount") == "numeric(14,4)"
    assert column_type(db, "report", "biggest") == "numeric"
    assert db.execute("SELECT * FROM report ORDER BY 1").fetchall() == [
        ("ann", 10.5, 10.5),
        ("bob", 20, 20),
    ]
    assert snapshot(db) == before
    assert oid(db, "notes") == notes, "a view that does not use the column must be left alone"
    assert "3 views recreated" in capsys.readouterr().out


def test_type_changes_are_reported(db, dsn, capsys):
    db.execute("CREATE TABLE t (id int); CREATE VIEW v AS SELECT id FROM t")
    assert main(["apply", "-d", dsn, "-c", "ALTER TABLE t ALTER id TYPE bigint"]) == 0
    assert "public.v.id: integer -> bigint" in capsys.readouterr().out


def test_check_changes_nothing(db, dsn, capsys):
    db.execute(SHOP)
    before = oid(db, "report")
    assert main(["check", "-d", dsn, "-c", RETYPE]) == 0
    assert "rolled back" in capsys.readouterr().out
    assert column_type(db, "orders", "amount") == "numeric(10,2)"
    assert oid(db, "report") == before


def test_plan_output_is_a_working_script(db, dsn, capsys):
    db.execute(SHOP)
    before = snapshot(db)
    assert main(["plan", "-d", dsn, "-c", RETYPE + " -- widen"]) == 0
    script = capsys.readouterr().out
    assert column_type(db, "orders", "amount") == "numeric(10,2)"
    db.execute(script)
    assert column_type(db, "orders", "amount") == "numeric(14,4)"
    assert snapshot(db) == before


def test_plan_without_transaction(db, dsn, capsys, tmp_path):
    db.execute(SHOP)
    out = tmp_path / "migration.sql"
    args = ["plan", "-d", dsn, "-c", RETYPE, "--no-transaction", "--no-data", "-o", str(out)]
    assert main(args) == 0
    script = out.read_text()
    assert "BEGIN;" not in script and "COMMIT;" not in script
    assert "\n-- REFRESH MATERIALIZED VIEW public.big_customers;" in script
    assert "CASCADE" not in script


def test_all_metadata_survives(db, dsn):
    db.execute("""
        CREATE SCHEMA "Odd Schema";
        CREATE TABLE "Odd Schema"."Base" (id int, "Val" int, "select" text);
        CREATE FUNCTION noop() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$;
        CREATE TABLE audit (id int);
        GRANT USAGE ON SCHEMA "Odd Schema" TO pgr_owner;
        GRANT SELECT ON "Odd Schema"."Base" TO pgr_owner;
        INSERT INTO "Odd Schema"."Base" VALUES (1, 5, 'x'), (2, 9, 'y');

        CREATE VIEW "Odd Schema"."V ""1" WITH (security_barrier, check_option = local) AS
            SELECT id, "Val", "select" FROM "Odd Schema"."Base" WHERE "Val" > 0;
        COMMENT ON VIEW "Odd Schema"."V ""1" IS 'it''s a \\ comment';
        COMMENT ON COLUMN "Odd Schema"."V ""1"."Val" IS 'a column';
        ALTER VIEW "Odd Schema"."V ""1" ALTER COLUMN "select" SET DEFAULT 'dflt';
        ALTER VIEW "Odd Schema"."V ""1" OWNER TO pgr_owner;
        GRANT SELECT, INSERT ON "Odd Schema"."V ""1" TO "Pgr Writer" WITH GRANT OPTION;
        GRANT SELECT ON "Odd Schema"."V ""1" TO PUBLIC;
        GRANT UPDATE ("Val", "select") ON "Odd Schema"."V ""1" TO pgr_reader;

        CREATE MATERIALIZED VIEW mv WITH (fillfactor = 70) AS
            SELECT id, "Val" AS val, "Val" % 7 AS m FROM "Odd Schema"."V ""1";
        CREATE UNIQUE INDEX mv_id ON mv (id);
        CREATE INDEX "Mv Expr" ON mv ((val + 1)) WHERE val > 3;
        ALTER MATERIALIZED VIEW mv CLUSTER ON mv_id;
        COMMENT ON INDEX "Mv Expr" IS 'why this exists';
        COMMENT ON MATERIALIZED VIEW mv IS 'cached';
        ALTER MATERIALIZED VIEW mv ALTER COLUMN val SET STATISTICS 500;
        CREATE STATISTICS mv_stats ON val, m FROM mv;
        COMMENT ON STATISTICS mv_stats IS 'correlated';

        CREATE MATERIALIZED VIEW empty_mv AS SELECT * FROM mv WITH NO DATA;

        CREATE VIEW joined AS SELECT a.id, b.val FROM "Odd Schema"."V ""1" a JOIN mv b USING (id);
        CREATE TRIGGER joined_ins INSTEAD OF INSERT ON joined
            FOR EACH ROW EXECUTE FUNCTION noop();
        COMMENT ON TRIGGER joined_ins ON joined IS 'routes writes';
        CREATE RULE joined_del AS ON DELETE TO joined DO INSTEAD
            INSERT INTO audit SELECT id FROM "Odd Schema"."V ""1" WHERE id = OLD.id;
        REVOKE ALL ON joined FROM CURRENT_USER;
        GRANT SELECT ON joined TO CURRENT_USER;
    """)
    before = snapshot(db)
    change = 'ALTER TABLE "Odd Schema"."Base" ALTER COLUMN "Val" TYPE bigint'
    assert main(["apply", "-d", dsn, "-c", change]) == 0
    assert snapshot(db) == before
    assert column_type(db, "joined", "val") == "bigint"
    db.execute("DELETE FROM joined WHERE id = 2")
    assert db.execute("SELECT id FROM audit").fetchall() == [(2,)]


def test_default_privileges_do_not_leak_access(db, dsn):
    db.execute("""
        CREATE TABLE t (id int);
        CREATE VIEW secret AS SELECT id FROM t;
        ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO pgr_reader, PUBLIC;
    """)
    assert main(["apply", "-d", dsn, "-c", "ALTER TABLE t ALTER id TYPE bigint"]) == 0
    allowed = db.execute("SELECT has_table_privilege('pgr_reader', 'secret', 'SELECT')").fetchone()
    assert allowed == (False,)


def test_partitions_with_their_own_views(db, dsn):
    db.execute("""
        CREATE TABLE ev (id int, at date) PARTITION BY RANGE (at);
        CREATE TABLE ev_2026 PARTITION OF ev FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');
        CREATE VIEW only_2026 AS SELECT id FROM ev_2026;
        CREATE VIEW all_ev AS SELECT id FROM ev;
    """)
    assert main(["apply", "-d", dsn, "-c", "ALTER TABLE ev ALTER id TYPE bigint"]) == 0
    assert column_type(db, "only_2026", "id") == "bigint"
    assert column_type(db, "all_ev", "id") == "bigint"


def test_redefine_view_with_dependents(db, dsn, capsys):
    db.execute(SHOP)
    db.execute("COMMENT ON VIEW order_totals IS 'keep me'")
    db.execute("GRANT SELECT ON order_totals TO pgr_reader")
    # Reordering columns is something CREATE OR REPLACE VIEW rejects on its own.
    change = """
        CREATE OR REPLACE VIEW order_totals AS
        SELECT max(amount) AS biggest, customer, sum(amount) AS total, count(*) AS n
        FROM orders GROUP BY customer
    """
    with pytest.raises(psycopg.errors.InvalidTableDefinition):
        db.execute(change)
    before = snapshot(db)
    assert main(["apply", "-d", dsn, "-c", change]) == 0
    after = snapshot(db)
    changed = "public.order_totals"
    assert after[changed]["columns"] == ["biggest", "customer", "total", "n"]
    for aspect in ("comment", "privileges", "owner"):
        assert after[changed][aspect] == before[changed][aspect]
    del before[changed], after[changed]
    assert after == before
    assert "2 views recreated, 1 redefined" in capsys.readouterr().out


def test_redefine_matview_keeps_indexes(db, dsn):
    db.execute(SHOP)
    db.execute(
        "CREATE INDEX i1 ON big_customers (customer); CREATE INDEX i2 ON big_customers ((1))"
    )
    change = """
        DROP MATERIALIZED VIEW big_customers;
        CREATE MATERIALIZED VIEW big_customers AS SELECT customer, biggest FROM order_totals;
        CREATE INDEX i2 ON big_customers (biggest);
    """
    assert main(["apply", "-d", dsn, "-c", change]) == 0
    assert [i[0] for i in snapshot(db)["public.big_customers"]["indexes"]] == ["i1", "i2"]


def test_drop_column_needs_new_definition(db, dsn, capsys):
    db.execute(SHOP)
    drop = "ALTER TABLE orders DROP COLUMN note;"
    assert main(["apply", "-d", dsn, "-c", drop]) == 1
    err = capsys.readouterr().err
    assert "public.notes" in err and "new definition" in err
    assert column_type(db, "orders", "note") == "text"

    change = drop + "CREATE VIEW notes AS SELECT id FROM orders"
    assert main(["apply", "-d", dsn, "-c", change]) == 0
    assert snapshot(db)["public.notes"]["columns"] == ["id"]


def test_change_can_drop_a_view_for_good(db, dsn):
    db.execute(SHOP)
    change = "DROP VIEW notes; ALTER TABLE orders DROP COLUMN note"
    assert main(["apply", "-d", dsn, "-c", change]) == 0
    assert "public.notes" not in snapshot(db)


def test_swap_table(db, dsn):
    db.execute(SHOP)
    before = snapshot(db)
    change = """
        CREATE TABLE orders_new (LIKE orders);
        INSERT INTO orders_new SELECT * FROM orders;
        DROP TABLE orders;
        ALTER TABLE orders_new RENAME TO orders;
    """
    assert main(["apply", "-d", dsn, "-c", change]) == 0
    assert snapshot(db) == before
    assert db.execute("SELECT count(*) FROM report").fetchone() == (2,)


def test_no_data_refreshes_after_commit(db, dsn):
    db.execute(SHOP)
    before = snapshot(db)
    assert main(["apply", "-d", dsn, "--no-data", "-c", RETYPE]) == 0
    assert snapshot(db) == before
    assert db.execute("SELECT count(*) FROM big_customers").fetchone() == (2,)


def test_on_covers_changes_we_cannot_see(db, dsn, capsys):
    db.execute(SHOP)
    hidden = f"DO $$ BEGIN EXECUTE '{RETYPE}'; END $$"
    assert main(["apply", "-d", dsn, "-c", hidden]) == 1
    assert "--on" in capsys.readouterr().err
    assert main(["apply", "-d", dsn, "-c", hidden, "--on", "orders.amount"]) == 0
    assert column_type(db, "orders", "amount") == "numeric(14,4)"


@pytest.mark.parametrize(
    "extra, expected",
    [
        (
            "CREATE FUNCTION f() RETURNS SETOF order_totals LANGUAGE sql "
            "AS 'SELECT * FROM order_totals'",
            "function f()",
        ),
        ("CREATE TABLE uses_type (x order_totals)", "uses_type"),
        (
            "CREATE TABLE p (id int); CREATE POLICY pol ON p "
            "USING (EXISTS (SELECT 1 FROM order_totals))",
            "policy pol",
        ),
    ],
)
def test_refuses_when_something_else_depends_on_a_view(db, dsn, capsys, extra, expected):
    db.execute(SHOP)
    db.execute(extra)
    assert main(["plan", "-d", dsn, "-c", RETYPE]) == 1
    captured = capsys.readouterr()
    assert expected in captured.err
    assert captured.out == ""


def test_warns_about_policies_on_the_column(db, dsn, capsys):
    db.execute("CREATE TABLE t (id int, owner text); CREATE POLICY own ON t USING (owner = 'a')")
    assert main(["plan", "-d", dsn, "-c", "ALTER TABLE t ALTER owner TYPE varchar"]) == 0
    assert "policy own" in capsys.readouterr().err


def test_deps_tree(db, dsn, capsys):
    db.execute(SHOP)
    assert main(["deps", "-d", dsn, "orders.amount"]) == 0
    assert capsys.readouterr().out == (
        "public.orders.amount\n"
        "└── public.order_totals\n"
        "    ├── public.big_customers (materialized)\n"
        "    │   └── public.report\n"
        "    └── public.report\n"
    )


def test_unknown_names(db, dsn, capsys):
    db.execute(SHOP)
    assert main(["deps", "-d", dsn, "orders.nope"]) == 1
    assert "no column nope" in capsys.readouterr().err
    assert main(["deps", "-d", dsn, "nope"]) == 1
    assert "No such table" in capsys.readouterr().err


def test_lock_timeout(db, dsn, capsys):
    db.execute(SHOP)
    with psycopg.connect(dsn) as other:
        other.execute("SELECT * FROM report")
        assert main(["apply", "-d", dsn, "--lock-timeout", "200ms", "-c", RETYPE]) == 1
    assert "lock timeout" in capsys.readouterr().err


@pytest.mark.parametrize("broken", ["_column_metadata", "_indexes", "_grant_statements"])
def test_nothing_is_committed_when_metadata_goes_missing(db, dsn, capsys, monkeypatch, broken):
    db.execute(SHOP)
    db.execute("""
        COMMENT ON COLUMN order_totals.total IS 'net';
        CREATE INDEX ON big_customers (customer);
        GRANT SELECT ON report TO pgr_reader;
    """)
    before = snapshot(db)
    monkeypatch.setattr(f"pgrestack.plan.{broken}", lambda *args: [])
    assert main(["apply", "-d", dsn, "-c", RETYPE]) == 1
    assert "do not match the originals" in capsys.readouterr().err
    assert column_type(db, "orders", "amount") == "numeric(10,2)"
    assert snapshot(db) == before
