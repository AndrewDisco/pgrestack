import pytest

from pgrestack.errors import PgrestackError
from pgrestack.sqlscan import COLUMN, DEFINE, RELATION, Target, parse_name, scan


def targets(sql):
    return scan(sql).targets


@pytest.mark.parametrize(
    "sql",
    [
        "ALTER TABLE orders ALTER COLUMN amount TYPE numeric(12,2)",
        "alter table orders alter amount type numeric(12, 2);",
        "ALTER TABLE IF EXISTS ONLY Orders ALTER COLUMN Amount SET DATA TYPE bigint",
        'ALTER TABLE "orders" ALTER COLUMN "amount" TYPE bigint USING amount::bigint',
        "ALTER TABLE orders DROP COLUMN IF EXISTS amount CASCADE",
        "ALTER TABLE orders DROP amount",
        "/* a /* nested */ comment */ ALTER TABLE orders -- hi\n DROP COLUMN amount",
    ],
)
def test_column_changes(sql):
    assert targets(sql) == [Target(COLUMN, ("orders",), "amount")]


def test_several_actions_in_one_alter():
    sql = """ALTER TABLE public.orders
        ALTER COLUMN a TYPE numeric(10,2) USING round(a, 2),
        ADD COLUMN b int,
        DROP CONSTRAINT orders_a_check,
        ALTER COLUMN c SET DEFAULT 0,
        DROP COLUMN d"""
    rel = ("public", "orders")
    assert targets(sql) == [Target(COLUMN, rel, "a"), Target(COLUMN, rel, "d")]


def test_quoted_names_keep_case():
    assert targets('ALTER TABLE "My.Schema"."Or""ders" DROP COLUMN "Amt"') == [
        Target(COLUMN, ("My.Schema", 'Or"ders'), "Amt")
    ]


def test_text_inside_literals_is_ignored():
    sql = """
        INSERT INTO log VALUES ('it''s; ALTER TABLE a DROP COLUMN b;');
        SELECT E'\\'; DROP TABLE a; ';
        DO $x$ BEGIN DROP TABLE a; COMMIT; END $x$;
        -- DROP TABLE a;
    """
    assert targets(sql) == []


def test_drop_and_define():
    sql = """
        DROP VIEW IF EXISTS a, s.b CASCADE;
        CREATE OR REPLACE VIEW a AS SELECT 1;
        CREATE MATERIALIZED VIEW IF NOT EXISTS m AS SELECT 1;
        CREATE TABLE t (id int);
    """
    assert targets(sql) == [
        Target(RELATION, ("a",)),
        Target(RELATION, ("s", "b")),
        Target(DEFINE, ("a",)),
        Target(DEFINE, ("m",), materialized=True),
    ]


def test_created_objects_are_recorded():
    result = scan("""
        CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS i1 ON m (id);
        CREATE INDEX ON m (id);
        CREATE OR REPLACE TRIGGER tr INSTEAD OF INSERT ON v EXECUTE FUNCTION f();
        COMMENT ON VIEW s.v IS 'x';
        GRANT SELECT ON v TO bob;
        SET LOCAL search_path = s;
    """)
    assert result.created_indexes == {"i1"}
    assert result.created_triggers == {"tr"}
    assert result.commented == {("s", "v")}
    assert result.has_grants
    assert result.sets_search_path


@pytest.mark.parametrize("sql", ["BEGIN; SELECT 1", "SELECT 1; commit;", "\\i other.sql"])
def test_transaction_control_and_psql_commands_are_rejected(sql):
    with pytest.raises(PgrestackError):
        scan(sql)


def test_begin_atomic_body_is_one_statement():
    sql = """
        CREATE FUNCTION f() RETURNS int LANGUAGE sql
        BEGIN ATOMIC SELECT 1; SELECT CASE WHEN true THEN 1 ELSE 2 END; END;
        ALTER TABLE t DROP COLUMN c;
    """
    assert targets(sql) == [Target(COLUMN, ("t",), "c")]


@pytest.mark.parametrize("sql", ["SELECT 'oops", 'SELECT "oops', "SELECT $$oops", "/* oops"])
def test_unterminated_input(sql):
    with pytest.raises(PgrestackError):
        scan(sql)


def test_parse_name():
    assert parse_name('public."Big".col') == ("public", "Big", "col")
    for bad in ("", "a b", "a.b.c.d", "a."):
        with pytest.raises(PgrestackError):
            parse_name(bad)


def test_dropped_functions_and_policies():
    result = scan("""
        DROP FUNCTION IF EXISTS f(int, text), app."G" CASCADE;
        DROP PROCEDURE p;
        DROP POLICY IF EXISTS "My pol" ON app.t;
    """)
    assert result.dropped_functions == {("f",), ("app", "G"), ("p",)}
    assert result.dropped_policies == {("My pol", ("app", "t"))}
