"""Everything we read from the PostgreSQL system catalogs."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import NamedTuple

import psycopg

VIEW_KINDS = ("v", "m")


class Relation(NamedTuple):
    oid: int
    name: str  # schema-qualified and quoted, safe to put in SQL
    kind: str  # pg_class.relkind

    @property
    def is_view(self) -> bool:
        return self.kind in VIEW_KINDS


class Grant(NamedTuple):
    grantee: str  # quoted role name or PUBLIC
    privilege: str
    grantable: bool


@dataclass
class Column:
    name: str
    type: str
    comment: str | None = None
    default: str | None = None
    stats_target: int | None = None
    grants: list[Grant] = field(default_factory=list)


@dataclass
class Index:
    name: str  # bare name, unquoted
    qualified: str
    quoted: str
    definition: str
    clustered: bool
    tablespace: str | None
    comment: str | None


@dataclass
class SubObject:
    """A trigger, rewrite rule or extended statistics object that lives on a view."""

    name: str  # bare name, unquoted
    quoted: str
    definition: str
    comment: str | None


@dataclass
class View:
    oid: int
    name: str
    kind: str
    definition: str
    owner: str
    populated: bool
    size: int
    options: list[tuple[str, str]]
    tablespace: str | None
    access_method: str | None
    comment: str | None
    columns: list[Column] = field(default_factory=list)
    grants: list[Grant] = field(default_factory=list)
    owner_privileges: frozenset[str] = frozenset()  # what an owner holds by default
    default_grantees: list[str] = field(default_factory=list)
    indexes: list[Index] = field(default_factory=list)
    triggers: list[SubObject] = field(default_factory=list)
    rules: list[SubObject] = field(default_factory=list)
    statistics: list[SubObject] = field(default_factory=list)

    @property
    def materialized(self) -> bool:
        return self.kind == "m"

    @property
    def sql_kind(self) -> str:
        return "MATERIALIZED VIEW" if self.materialized else "VIEW"


def _quote(part: str) -> str:
    return '"' + part.replace('"', '""') + '"'


def find_relation(conn: psycopg.Connection, parts: tuple[str, ...]) -> Relation | None:
    """Look a name up using the current search_path."""
    row = conn.execute(
        """
        SELECT c.oid, format('%%I.%%I', n.nspname, c.relname), c.relkind::text
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.oid = to_regclass(%s)
        """,
        (".".join(_quote(p) for p in parts),),
    ).fetchone()
    return Relation(*row) if row else None


def find_columns(conn: psycopg.Connection, oid: int, column: str) -> list[tuple[int, int]]:
    """(table oid, attnum) for a column, including inheritance children and partitions."""
    return conn.execute(
        """
        WITH RECURSIVE family AS (
            SELECT %s::oid AS oid
            UNION
            SELECT i.inhrelid FROM pg_inherits i JOIN family f ON i.inhparent = f.oid
        )
        SELECT a.attrelid, a.attnum::int
        FROM family f JOIN pg_attribute a ON a.attrelid = f.oid
        WHERE a.attname = %s AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY a.attrelid <> %s, a.attrelid
        """,
        (oid, column, oid),
    ).fetchall()


def views_using(
    conn: psycopg.Connection, oids: list[int], attnum: int | None = None
) -> list[tuple[int, int, bool]]:
    """(used oid, view oid, via_query) for views that directly use the given relations.

    via_query is False when only an extra rewrite rule on the view uses the relation, which
    matters for dropping but not for the order views are created in.
    """
    return conn.execute(
        """
        SELECT d.refobjid, r.ev_class, bool_or(r.rulename = '_RETURN')
        FROM pg_depend d
        JOIN pg_rewrite r ON r.oid = d.objid
        JOIN pg_class c ON c.oid = r.ev_class
        WHERE d.classid = 'pg_rewrite'::regclass
          AND d.refclassid = 'pg_class'::regclass
          AND d.refobjid = ANY(%s::oid[])
          AND (%s::int IS NULL OR d.refobjsubid = %s::int)
          AND r.ev_class <> d.refobjid
          AND c.relkind IN ('v', 'm')
        GROUP BY 1, 2
        ORDER BY 1, 2
        """,
        (oids, attnum, attnum),
    ).fetchall()


def other_dependents(
    conn: psycopg.Connection, oids: list[int], attnum: int | None = None
) -> list[tuple[str, str]]:
    """(object, what it depends on) for dependents that are not views.

    With attnum, list what stops PostgreSQL from retyping that column: policies, triggers,
    functions, rules and generated columns. Without it, list outside objects that stop the
    relations from being dropped, leaving out anything that belongs to the relations.
    """
    return conn.execute(
        """
        WITH ref AS (
            SELECT 'pg_class'::regclass AS classid, r.oid AS objid, r.oid AS rel
            FROM unnest(%(oids)s::oid[]) AS r(oid)
            UNION ALL
            SELECT 'pg_type'::regclass, x.type_oid, t.typrelid
            FROM pg_type t CROSS JOIN LATERAL (VALUES (t.oid), (t.typarray)) AS x(type_oid)
            WHERE t.typrelid = ANY(%(oids)s::oid[]) AND x.type_oid <> 0 AND %(att)s::int IS NULL
        ),
        dependent AS (
            SELECT d.*, ref.rel, rwc.relkind AS rule_relkind,
                   ad.adnum, att.attgenerated,
                   coalesce(rw.ev_class, tg.tgrelid, po.polrelid, co.conrelid, ad.adrelid,
                            st.stxrelid,
                            CASE WHEN d.classid = 'pg_class'::regclass THEN d.objid END
                   ) AS owner_rel
            FROM ref
            JOIN pg_depend d ON d.refclassid = ref.classid AND d.refobjid = ref.objid
            LEFT JOIN pg_rewrite rw ON d.classid = 'pg_rewrite'::regclass AND rw.oid = d.objid
            LEFT JOIN pg_class rwc ON rwc.oid = rw.ev_class
            LEFT JOIN pg_trigger tg ON d.classid = 'pg_trigger'::regclass AND tg.oid = d.objid
            LEFT JOIN pg_policy po ON d.classid = 'pg_policy'::regclass AND po.oid = d.objid
            LEFT JOIN pg_constraint co
                   ON d.classid = 'pg_constraint'::regclass AND co.oid = d.objid
            LEFT JOIN pg_attrdef ad ON d.classid = 'pg_attrdef'::regclass AND ad.oid = d.objid
            LEFT JOIN pg_attribute att ON att.attrelid = ad.adrelid AND att.attnum = ad.adnum
            LEFT JOIN pg_statistic_ext st
                   ON d.classid = 'pg_statistic_ext'::regclass AND st.oid = d.objid
        )
        SELECT DISTINCT pg_describe_object(classid, objid, 0),
               pg_describe_object('pg_class'::regclass, rel, coalesce(%(att)s::int, 0))
        FROM dependent
        WHERE CASE WHEN %(att)s::int IS NULL THEN
                deptype = 'n'
                AND (owner_rel IS NULL OR owner_rel <> ALL(%(oids)s::oid[]))
                AND NOT (refclassid = 'pg_class'::regclass
                         AND coalesce(rule_relkind IN ('v', 'm'), false))
            ELSE
                refobjsubid = %(att)s::int
                AND deptype IN ('n', 'a')
                AND (classid IN ('pg_policy'::regclass, 'pg_proc'::regclass,
                                 'pg_trigger'::regclass)
                     OR rule_relkind NOT IN ('v', 'm')
                     OR (attgenerated <> '' AND adnum <> %(att)s::int))
            END
        ORDER BY 1, 2
        """,
        {"oids": oids, "att": attnum},
    ).fetchall()


def unmanageable_views(conn: psycopg.Connection, oids: list[int]) -> list[str]:
    """Reasons why some of these views cannot be dropped and recreated by us."""
    rows = conn.execute(
        """
        SELECT format('%%I.%%I belongs to extension %%I', n.nspname, c.relname, e.extname)
        FROM pg_depend d
        JOIN pg_extension e ON e.oid = d.refobjid
        JOIN pg_class c ON c.oid = d.objid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE d.classid = 'pg_class'::regclass AND d.deptype = 'e'
          AND d.refclassid = 'pg_extension'::regclass AND c.oid = ANY(%(oids)s::oid[])
        UNION ALL
        SELECT format('%%I is a temporary view of some session', c.relname)
        FROM pg_class c
        WHERE c.relpersistence = 't' AND c.oid = ANY(%(oids)s::oid[])
        ORDER BY 1
        """,
        {"oids": oids},
    ).fetchall()
    return [r[0] for r in rows]


def load_views(conn: psycopg.Connection, oids: list[int]) -> dict[int, View]:
    """Snapshot views with everything needed to put them back.

    Must run with an empty search_path so that definitions come out fully qualified.
    """
    views: dict[int, View] = {}
    for row in conn.execute(
        """
        SELECT c.oid, format('%%I.%%I', n.nspname, c.relname), c.relkind::text,
               rtrim(pg_get_viewdef(c.oid), E'; \\n'), quote_ident(pg_get_userbyid(c.relowner)),
               c.relispopulated, pg_total_relation_size(c.oid),
               ARRAY(SELECT option_name FROM pg_options_to_table(c.reloptions)),
               ARRAY(SELECT quote_literal(option_value) FROM pg_options_to_table(c.reloptions)),
               (SELECT quote_ident(spcname) FROM pg_tablespace WHERE oid = c.reltablespace),
               (SELECT quote_ident(amname) FROM pg_am WHERE oid = c.relam AND amname <> 'heap'),
               quote_literal(obj_description(c.oid, 'pg_class')),
               ARRAY(SELECT privilege_type FROM aclexplode(acldefault('r', c.relowner))),
               ARRAY(SELECT DISTINCT CASE WHEN a.grantee = 0 THEN 'PUBLIC'
                                     ELSE quote_ident(pg_get_userbyid(a.grantee)) END
                     FROM pg_default_acl da, aclexplode(da.defaclacl) a
                     WHERE da.defaclobjtype = 'r' AND da.defaclnamespace IN (0, c.relnamespace)
                       AND a.grantee <> c.relowner ORDER BY 1)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.oid = ANY(%s::oid[])
        """,
        (oids,),
    ):
        views[row[0]] = View(
            oid=row[0],
            name=row[1],
            kind=row[2],
            definition=row[3],
            owner=row[4],
            populated=row[5],
            size=row[6],
            options=list(zip(row[7], row[8], strict=True)),
            tablespace=row[9],
            access_method=row[10],
            comment=row[11],
            owner_privileges=frozenset(row[12]),
            default_grantees=row[13],
        )

    columns: dict[tuple[int, int], Column] = {}
    for oid, attnum, *values in conn.execute(
        """
        SELECT a.attrelid, a.attnum::int, quote_ident(a.attname),
               format_type(a.atttypid, a.atttypmod),
               quote_literal(col_description(a.attrelid, a.attnum)),
               pg_get_expr(d.adbin, d.adrelid), nullif(a.attstattarget, -1)::int
        FROM pg_attribute a
        LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE a.attrelid = ANY(%s::oid[]) AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY 1, 2
        """,
        (oids,),
    ):
        columns[oid, attnum] = Column(*values)
        views[oid].columns.append(columns[oid, attnum])

    for oid, attnum, *values in conn.execute(
        """
        SELECT x.oid, x.attnum, CASE WHEN a.grantee = 0 THEN 'PUBLIC'
                                ELSE quote_ident(pg_get_userbyid(a.grantee)) END,
               a.privilege_type, bool_or(a.is_grantable)
        FROM (
            SELECT oid, 0 AS attnum, coalesce(relacl, acldefault('r', relowner)) AS acl
            FROM pg_class WHERE oid = ANY(%(oids)s::oid[])
            UNION ALL
            SELECT attrelid, attnum::int, attacl FROM pg_attribute
            WHERE attrelid = ANY(%(oids)s::oid[]) AND attnum > 0 AND NOT attisdropped
        ) x, aclexplode(x.acl) a
        GROUP BY 1, 2, 3, 4
        ORDER BY 1, 2, 3, 4
        """,
        {"oids": oids},
    ):
        holder = columns[oid, attnum] if attnum else views[oid]
        holder.grants.append(Grant(*values))

    for oid, *values in conn.execute(
        """
        SELECT i.indrelid, c.relname, format('%%I.%%I', n.nspname, c.relname),
               quote_ident(c.relname), pg_get_indexdef(c.oid), i.indisclustered,
               (SELECT quote_ident(spcname) FROM pg_tablespace WHERE oid = c.reltablespace),
               quote_literal(obj_description(c.oid, 'pg_class'))
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE i.indrelid = ANY(%s::oid[])
        ORDER BY 1, 2
        """,
        (oids,),
    ):
        views[oid].indexes.append(Index(*values))

    for attribute, query in _SUB_OBJECTS.items():
        for oid, *values in conn.execute(query, (oids,)):
            getattr(views[oid], attribute).append(SubObject(*values))
    return views


_SUB_OBJECTS = {
    "triggers": """
        SELECT tgrelid, tgname, quote_ident(tgname), pg_get_triggerdef(oid),
               quote_literal(obj_description(oid, 'pg_trigger'))
        FROM pg_trigger WHERE tgrelid = ANY(%s::oid[]) AND NOT tgisinternal
        ORDER BY 1, 2
    """,
    "rules": """
        SELECT ev_class, rulename, quote_ident(rulename), rtrim(pg_get_ruledef(oid), ';'),
               quote_literal(obj_description(oid, 'pg_rewrite'))
        FROM pg_rewrite WHERE ev_class = ANY(%s::oid[]) AND rulename <> '_RETURN'
        ORDER BY 1, 2
    """,
    "statistics": """
        SELECT s.stxrelid, s.stxname, format('%%I.%%I', n.nspname, s.stxname),
               pg_get_statisticsobjdef(s.oid),
               quote_literal(obj_description(s.oid, 'pg_statistic_ext'))
        FROM pg_statistic_ext s JOIN pg_namespace n ON n.oid = s.stxnamespace
        WHERE s.stxrelid = ANY(%s::oid[])
        ORDER BY 1, 2
    """,
}


@contextmanager
def empty_search_path(conn: psycopg.Connection) -> Iterator[None]:
    row = conn.execute("SELECT current_setting('search_path')").fetchone()
    assert row is not None
    conn.execute("SELECT set_config('search_path', '', true)")
    yield
    # On error the transaction is aborted anyway, so there is nothing to restore then.
    conn.execute("SELECT set_config('search_path', %s, true)", row)
