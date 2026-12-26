"""Functions and policies that depend on the views being recreated."""

import pytest
from test_database import RETYPE, SHOP, column_type, oid, snapshot

from pgrestack.cli import main

ROW_FUNCTION = """
    CREATE FUNCTION totals_for(who text) RETURNS SETOF order_totals LANGUAGE sql STABLE
        AS 'SELECT * FROM order_totals WHERE customer = who';
"""
POLICY = """
    CREATE TABLE p (id int, customer text);
    INSERT INTO p VALUES (1, 'ann'), (2, 'zed');
    ALTER TABLE p ENABLE ROW LEVEL SECURITY;
    GRANT SELECT ON p, order_totals TO pgr_reader;
    CREATE POLICY pol ON p USING (EXISTS (
        SELECT 1 FROM order_totals t WHERE t.customer = p.customer));
"""


def routines(db):
    """Everything about the functions in public except their oid."""
    return db.execute("""
        SELECT p.oid::regprocedure::text, pg_get_functiondef(p.oid), pg_get_userbyid(proowner),
               ARRAY(SELECT concat_ws(' ', grantee::regrole, privilege_type, is_grantable)
                     FROM aclexplode(coalesce(proacl, acldefault('f', proowner))) ORDER BY 1),
               obj_description(p.oid, 'pg_proc'),
               ARRAY(SELECT refobjid::int FROM pg_depend
                     WHERE classid = 'pg_proc'::regclass AND objid = p.oid AND deptype = 'x')
        FROM pg_proc p WHERE pronamespace = 'public'::regnamespace ORDER BY 1
    """).fetchall()


def policies(db):
    return db.execute("""
        SELECT polname, polrelid::regclass::text, polcmd, polpermissive, polroles::regrole[]::text,
               pg_get_expr(polqual, polrelid), pg_get_expr(polwithcheck, polrelid),
               obj_description(oid, 'pg_policy')
        FROM pg_policy ORDER BY 1, 2
    """).fetchall()


def rows_seen_by_reader(db, table):
    with db.transaction():
        db.execute("SET LOCAL ROLE pgr_reader")
        return db.execute(f"SELECT id FROM {table} ORDER BY 1").fetchall()


def test_function_returning_view_rows(db, dsn, capsys):
    db.execute(SHOP + ROW_FUNCTION)
    before = routines(db)
    assert main(["apply", "-d", dsn, "-c", RETYPE]) == 0
    assert routines(db) == before
    assert db.execute("SELECT total FROM totals_for('bob')").fetchall() == [(20,)]
    assert "3 views, 1 function recreated" in capsys.readouterr().out


def test_policy_reading_a_view(db, dsn, capsys):
    db.execute(SHOP + POLICY)
    before = policies(db)
    assert main(["apply", "-d", dsn, "-c", RETYPE]) == 0
    assert policies(db) == before
    assert rows_seen_by_reader(db, "p") == [(1,)]
    assert "3 views, 1 policy recreated" in capsys.readouterr().out


def test_function_metadata_survives(db, dsn):
    db.execute(SHOP)
    db.execute("""
        CREATE EXTENSION pg_trgm;
        CREATE FUNCTION "Odd ""f"(r order_totals, VARIADIC xs int[] DEFAULT '{1}') RETURNS int
            LANGUAGE plpgsql IMMUTABLE STRICT SECURITY DEFINER LEAKPROOF PARALLEL SAFE COST 7
            SET search_path = public, "Odd" AS $$ BEGIN RETURN 1; -- it's $function$
            END $$;
        COMMENT ON FUNCTION "Odd ""f" IS 'it''s odd';
        ALTER FUNCTION "Odd ""f" DEPENDS ON EXTENSION pg_trgm;
        ALTER FUNCTION "Odd ""f" OWNER TO pgr_owner;
        REVOKE ALL ON FUNCTION "Odd ""f" FROM PUBLIC, pgr_owner;
        GRANT EXECUTE ON FUNCTION "Odd ""f" TO "Pgr Writer" WITH GRANT OPTION;

        CREATE PROCEDURE proc(IN a order_totals[], INOUT b int) LANGUAGE plpgsql
            AS $$ BEGIN b := 1; END $$;
        GRANT EXECUTE ON PROCEDURE proc TO pgr_reader;
        CREATE FUNCTION many() RETURNS TABLE (t order_totals) LANGUAGE sql ROWS 5
            AS 'SELECT t FROM order_totals t';
    """)
    before = routines(db)
    assert main(["apply", "-d", dsn, "-c", RETYPE]) == 0
    assert routines(db) == before


def test_policy_metadata_survives(db, dsn):
    db.execute(SHOP)
    db.execute("""
        CREATE TABLE "P t" (id int, customer text);
        CREATE POLICY "a ""b" ON "P t" AS RESTRICTIVE FOR UPDATE TO pgr_reader, "Pgr Writer"
            USING (customer IN (SELECT customer FROM report))
            WITH CHECK (id > (SELECT count(*) FROM big_customers));
        COMMENT ON POLICY "a ""b" ON "P t" IS 'it''s strict';
        CREATE POLICY ins ON "P t" FOR INSERT
            WITH CHECK (EXISTS (SELECT 1 FROM order_totals t WHERE t.customer = "P t".customer));
        CREATE POLICY untouched ON "P t" FOR SELECT USING (true);
    """)
    untouched = "SELECT oid FROM pg_policy WHERE polname = 'untouched'"
    kept = db.execute(untouched).fetchone()
    before = policies(db)
    assert main(["apply", "-d", dsn, "-c", RETYPE]) == 0
    assert policies(db) == before
    assert db.execute(untouched).fetchone() == kept


def test_chain_through_functions(db, dsn):
    """view -> function -> view -> matview index function -> policy, all in the right order."""
    db.execute(SHOP + ROW_FUNCTION)
    db.execute("""
        CREATE FUNCTION a_total(who text) RETURNS numeric LANGUAGE sql STABLE
            BEGIN ATOMIC SELECT total FROM totals_for(who); END;
        CREATE VIEW a_view AS SELECT id, a_total(customer) AS total FROM orders;
        CREATE FUNCTION bucket(r order_totals) RETURNS int LANGUAGE sql IMMUTABLE AS 'SELECT 1';
        CREATE MATERIALIZED VIEW a_mv AS SELECT t FROM order_totals t;
        CREATE INDEX a_idx ON a_mv (bucket(t));
        CREATE TABLE p (id int);
        CREATE POLICY pol ON p USING (id IN (SELECT id FROM a_view) AND a_total('ann') > 0);
    """)
    before = snapshot(db), routines(db), policies(db)
    assert main(["apply", "-d", dsn, "-c", RETYPE]) == 0
    assert (snapshot(db), routines(db), policies(db)) == before
    assert db.execute("SELECT total FROM a_view ORDER BY id").fetchall() == [(10.5,), (20,)]


def test_unrelated_function_is_left_alone(db, dsn):
    db.execute(SHOP)
    db.execute("CREATE FUNCTION f() RETURNS SETOF notes LANGUAGE sql AS 'SELECT * FROM notes'")
    get = "SELECT 'f()'::regprocedure::oid"
    before = db.execute(get).fetchone()
    assert main(["apply", "-d", dsn, "-c", RETYPE]) == 0
    assert db.execute(get).fetchone() == before


def test_function_body_is_not_validated_with_our_search_path(db, dsn):
    db.execute(SHOP)
    db.execute("""
        CREATE SCHEMA app;
        CREATE TABLE app.hidden (id int);
        SET search_path = app, public;
        CREATE FUNCTION public.f() RETURNS SETOF order_totals LANGUAGE sql
            AS 'SELECT t.* FROM order_totals t, hidden';
        RESET search_path;
    """)
    assert main(["apply", "-d", dsn, "-c", RETYPE]) == 0


def test_default_privileges_on_functions(db, dsn):
    db.execute(SHOP + ROW_FUNCTION)
    db.execute("""
        CREATE FUNCTION private(order_totals) RETURNS int LANGUAGE sql AS 'SELECT 1';
        REVOKE ALL ON FUNCTION private FROM PUBLIC;
        ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
        ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT EXECUTE ON FUNCTIONS TO pgr_reader;
    """)
    before = routines(db)
    assert main(["apply", "-d", dsn, "-c", RETYPE]) == 0
    assert routines(db) == before
    get = "SELECT has_function_privilege('pgr_reader', %s, 'EXECUTE')"
    assert db.execute(get, ("private(order_totals)",)).fetchone() == (False,)
    assert db.execute(get, ("totals_for(text)",)).fetchone() == (True,)


def test_policies_are_back_before_matviews_are_filled(db, dsn):
    """A matview over a table with row level security must not be filled without its policies."""
    db.execute(SHOP + POLICY)
    # The policy is further down the chain than the matview, so depth alone gets this wrong.
    db.execute("""
        CREATE VIEW buyers AS SELECT customer FROM order_totals;
        DROP POLICY pol ON p;
        CREATE POLICY pol ON p USING (customer IN (SELECT customer FROM buyers));
        ALTER TABLE p FORCE ROW LEVEL SECURITY;
        CREATE MATERIALIZED VIEW a_mv AS
            SELECT id, (SELECT count(*) FROM order_totals) AS n FROM p;
    """)
    db.execute("GRANT CREATE ON SCHEMA public TO pgr_owner")
    for name in ("orders", "p"):
        db.execute(f"ALTER TABLE {name} OWNER TO pgr_owner")
    for name in ("order_totals", "report", "big_customers", "a_mv", "notes", "buyers"):
        db.execute(f"ALTER TABLE {name} OWNER TO pgr_owner")
    db.execute("SET ROLE pgr_owner; REFRESH MATERIALIZED VIEW a_mv; RESET ROLE")
    assert db.execute("SELECT id FROM a_mv").fetchall() == [(1,)]
    change = f"SET LOCAL ROLE pgr_owner; {RETYPE}"
    assert main(["apply", "-d", dsn, "-c", change]) == 0
    assert db.execute("SELECT id FROM a_mv").fetchall() == [(1,)]


def test_redefined_view_keeps_functions_and_policies(db, dsn):
    db.execute(SHOP + ROW_FUNCTION + POLICY)
    before = routines(db), policies(db)
    change = """
        DROP VIEW order_totals;
        CREATE VIEW order_totals AS SELECT max(amount) AS biggest, customer, sum(amount) AS total
        FROM orders GROUP BY customer
    """
    assert main(["apply", "-d", dsn, "-c", change]) == 0
    assert (routines(db), policies(db)) == before
    assert db.execute("SELECT * FROM totals_for('bob')").fetchall() == [(20, "bob", 20)]


def test_plan_script_handles_functions_and_policies(db, dsn, capsys):
    db.execute(SHOP + ROW_FUNCTION + POLICY)
    before = snapshot(db), routines(db), policies(db)
    assert main(["plan", "-d", dsn, "-c", RETYPE]) == 0
    script = capsys.readouterr().out
    assert "CASCADE" not in script and "OR REPLACE" not in script
    db.execute(script)
    assert column_type(db, "orders", "amount") == "numeric(14,4)"
    assert (snapshot(db), routines(db), policies(db)) == before


@pytest.mark.parametrize(
    "broken, message",
    [
        ("_function_privileges", "public.totals_for(who text): privileges would change"),
        ("_function_statements", "public.totals_for(who text): missing after the change"),
        ("_policy_statements", "pol ON public.p: missing after the change"),
    ],
)
def test_rolls_back_when_a_function_or_policy_does_not_match(
    db, dsn, capsys, monkeypatch, broken, message
):
    db.execute(SHOP + ROW_FUNCTION + POLICY)
    db.execute("REVOKE ALL ON FUNCTION totals_for FROM PUBLIC")
    before = snapshot(db), routines(db), policies(db), oid(db, "order_totals")
    monkeypatch.setattr(f"pgrestack.plan.{broken}", lambda *args: [])
    assert main(["apply", "-d", dsn, "-c", RETYPE]) == 1
    err = capsys.readouterr().err
    assert "do not match the originals" in err and message in err
    assert (snapshot(db), routines(db), policies(db), oid(db, "order_totals")) == before
    assert column_type(db, "orders", "amount") == "numeric(10,2)"


def test_rolls_back_when_a_function_no_longer_fits(db, dsn, capsys):
    db.execute(SHOP)
    db.execute("""
        CREATE FUNCTION f() RETURNS bigint LANGUAGE sql
            BEGIN ATOMIC SELECT count(note) FROM notes; END
    """)
    before = routines(db)
    change = "ALTER TABLE orders DROP COLUMN note; CREATE VIEW notes AS SELECT id FROM orders"
    assert main(["apply", "-d", dsn, "-c", change]) == 1
    err = capsys.readouterr().err
    assert "restore step for public.f()" in err and "CREATE VIEW" not in err.split("Statement")[0]
    assert routines(db) == before


@pytest.mark.parametrize(
    "extra, expected",
    [
        ("DROP FUNCTION IF EXISTS totals_for(text);", "drops the function public.totals_for"),
        ("DROP ROUTINE nope(int, text), public.totals_for;", "drops the function"),
        ("DROP POLICY IF EXISTS pol ON p;", "drops the policy pol ON public.p"),
    ],
)
def test_refuses_to_bring_back_what_the_change_drops(db, dsn, capsys, extra, expected):
    db.execute(SHOP + ROW_FUNCTION + POLICY)
    assert main(["plan", "-d", dsn, "-c", extra + RETYPE]) == 1
    captured = capsys.readouterr()
    assert expected in captured.err
    assert captured.out == ""


def test_does_not_overwrite_a_function_the_change_creates(db, dsn, capsys):
    db.execute(SHOP + ROW_FUNCTION)
    before = routines(db)
    change = (
        RETYPE
        + """;
        CREATE OR REPLACE FUNCTION totals_for(who text) RETURNS int LANGUAGE sql AS 'SELECT 1'
    """
    )
    assert main(["apply", "-d", dsn, "-c", change]) == 1
    assert "already exists" in capsys.readouterr().err
    assert routines(db) == before


@pytest.mark.parametrize(
    "extra, expected",
    [
        ("CREATE TABLE d (x numeric DEFAULT first_total())", "default value for column x"),
        ("CREATE TABLE c (x numeric CHECK (x > first_total()))", "constraint c_x_check"),
        (
            "CREATE AGGREGATE agg(order_totals) (SFUNC = array_append, STYPE = order_totals[])",
            "function agg(order_totals)",
        ),
    ],
)
def test_still_refuses_other_dependents(db, dsn, capsys, extra, expected):
    db.execute(SHOP)
    db.execute("""
        CREATE FUNCTION first_total() RETURNS numeric LANGUAGE sql
            BEGIN ATOMIC SELECT total FROM order_totals LIMIT 1; END
    """)
    if "AGGREGATE" in extra:
        db.execute("""
            CREATE FUNCTION step(order_totals[], order_totals) RETURNS order_totals[]
                LANGUAGE sql AS 'SELECT $1'
        """)
        extra = extra.replace("array_append", "step")
    db.execute(extra)
    assert main(["plan", "-d", dsn, "-c", RETYPE]) == 1
    captured = capsys.readouterr()
    assert "Cannot safely" in captured.err and expected in captured.err
    assert captured.out == ""


def test_function_using_both_column_and_view_gives_no_warning(db, dsn, capsys):
    db.execute(SHOP)
    db.execute("""
        CREATE FUNCTION f() RETURNS numeric LANGUAGE sql
            BEGIN ATOMIC SELECT max(o.amount) FROM orders o, order_totals; END
    """)
    assert main(["apply", "-d", dsn, "-c", RETYPE]) == 0
    assert "warning" not in capsys.readouterr().err


def test_deps_shows_functions_and_policies(db, dsn, capsys):
    db.execute(SHOP + ROW_FUNCTION + POLICY)
    assert main(["deps", "-d", dsn, "orders.amount"]) == 0
    assert capsys.readouterr().out == (
        "public.orders.amount\n"
        "└── public.order_totals\n"
        "    ├── pol ON public.p (policy)\n"
        "    ├── public.big_customers (materialized)\n"
        "    │   └── public.report\n"
        "    ├── public.report\n"
        "    └── public.totals_for(who text) (function)\n"
    )


def test_parsed_bodies_may_gain_casts(db, dsn):
    db.execute(SHOP)
    db.execute("""
        CREATE VIEW cheap AS SELECT id, amount FROM orders;
        CREATE FUNCTION f() RETURNS bigint LANGUAGE sql
            BEGIN ATOMIC SELECT count(*) FROM cheap WHERE amount < 15.5; END;
        CREATE FUNCTION g() RETURNS boolean LANGUAGE sql
            RETURN (SELECT max(amount) > 15.5 FROM cheap);
        CREATE TABLE p (id int);
        CREATE POLICY pol ON p USING (EXISTS (SELECT 1 FROM cheap WHERE amount < 15.5));
    """)
    before = dict((r[0], r[1]) for r in routines(db))
    assert main(["apply", "-d", dsn, "-c", "ALTER TABLE orders ALTER amount TYPE bigint"]) == 0
    after = dict((r[0], r[1]) for r in routines(db))
    assert after["f()"] != before["f()"] and after["g()"] != before["g()"]
    assert db.execute("SELECT f(), g()").fetchone() == (1, True)


def test_functions_that_call_each_other_are_refused(db, dsn, capsys):
    db.execute(SHOP)
    db.execute("""
        CREATE FUNCTION f() RETURNS bigint LANGUAGE sql
            BEGIN ATOMIC SELECT count(*) FROM order_totals; END;
        CREATE FUNCTION g() RETURNS bigint LANGUAGE sql BEGIN ATOMIC SELECT f(); END;
        CREATE OR REPLACE FUNCTION f() RETURNS bigint LANGUAGE sql
            BEGIN ATOMIC SELECT count(*) + g() FROM order_totals; END;
    """)
    assert main(["plan", "-d", dsn, "-c", RETYPE]) == 1
    assert "in a circle: public.f(), public.g()" in capsys.readouterr().err


def test_extension_functions_are_refused(db, dsn, capsys):
    db.execute(SHOP + ROW_FUNCTION)
    db.execute("""
        CREATE EXTENSION pg_trgm;
        ALTER EXTENSION pg_trgm ADD FUNCTION totals_for(text);
    """)
    assert main(["plan", "-d", dsn, "-c", RETYPE]) == 1
    assert "function totals_for(text) depends on" in capsys.readouterr().err


def test_rules_and_triggers_that_use_functions(db, dsn):
    db.execute(SHOP + ROW_FUNCTION)
    db.execute("""
        CREATE FUNCTION first_total() RETURNS numeric LANGUAGE sql
            BEGIN ATOMIC SELECT total FROM order_totals LIMIT 1; END;
        CREATE TABLE log (n numeric);
        CREATE FUNCTION noop() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$;
        CREATE RULE del AS ON DELETE TO order_totals DO INSTEAD INSERT INTO log
            SELECT total FROM totals_for(OLD.customer);
        CREATE VIEW plain AS SELECT 1 AS x;
        CREATE TRIGGER trg BEFORE INSERT ON plain
            FOR EACH STATEMENT WHEN (first_total() > 0) EXECUTE FUNCTION noop();
        ALTER VIEW plain ALTER COLUMN x SET DEFAULT first_total();
    """)
    before = snapshot(db), routines(db)
    assert main(["apply", "-d", dsn, "-c", RETYPE]) == 0
    assert (snapshot(db), routines(db)) == before
