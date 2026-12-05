"""Turn a change script plus the catalog snapshot into an ordered list of statements."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

import psycopg

from . import catalog
from .catalog import Grant, Relation, View
from .errors import PgrestackError
from .sqlscan import COLUMN, DEFINE, RELATION, ScanResult, Target, parse_name, scan

DROP = "drop"
CHANGE = "change"
RESTORE = "restore"


@dataclass
class Step:
    phase: str
    title: str
    statements: list[str]


@dataclass
class Plan:
    steps: list[Step] = field(default_factory=list)
    # Run after commit: matviews that were created empty to keep the transaction short.
    refresh: list[str] = field(default_factory=list)
    restored: dict[str, View] = field(default_factory=dict)  # recreated from the snapshot
    redefined: dict[str, View] = field(default_factory=dict)  # recreated by the change script
    warnings: list[str] = field(default_factory=list)


@dataclass
class Graph:
    """Views reachable from the targets, and how they hang together."""

    roots: list[tuple[str, int]] = field(default_factory=list)  # (label, oid)
    # used oid -> views that use it. Roots that are columns only list views using that column.
    users: dict[int, set[int]] = field(default_factory=lambda: defaultdict(set))
    # view oid -> views its query reads, which is what creation order has to respect
    reads: dict[int, set[int]] = field(default_factory=lambda: defaultdict(set))
    views: set[int] = field(default_factory=set)

    def add(self, edges: list[tuple[int, int, bool]]) -> set[int]:
        for used, view, via_query in edges:
            self.users[used].add(view)
            if via_query:
                self.reads[view].add(used)
        return {view for _, view, _ in edges}

    def expand(self, conn: psycopg.Connection, start: set[int]) -> None:
        frontier = start - self.views
        self.views |= start
        while frontier:
            found = self.add(catalog.views_using(conn, sorted(frontier)))
            frontier = found - self.views
            self.views |= found


def resolve_name(conn: psycopg.Connection, text: str) -> tuple[Relation, str | None]:
    """Resolve "orders", "public.orders", "orders.amount" or "public.orders.amount"."""
    parts = parse_name(text)
    if len(parts) < 3 and (relation := catalog.find_relation(conn, parts)):
        return relation, None
    if len(parts) > 1 and (relation := catalog.find_relation(conn, parts[:-1])):
        if catalog.find_columns(conn, relation.oid, parts[-1]):
            return relation, parts[-1]
        raise PgrestackError(f"{relation.name} has no column {parts[-1]}")
    raise PgrestackError(f"No such table, view or column: {text}")


def explore(conn: psycopg.Connection, relation: Relation, column: str | None) -> Graph:
    graph = Graph()
    _add_root(conn, graph, relation, column)
    return graph


def _add_root(
    conn: psycopg.Connection, graph: Graph, relation: Relation, column: str | None
) -> list[tuple[int, int | None]]:
    """Add everything that uses the relation or column. Returns the (oid, attnum) looked at."""
    places: list[tuple[int, int | None]] = [(relation.oid, None)]
    if column is not None:
        places = list(catalog.find_columns(conn, relation.oid, column))
    found: set[int] = set()
    for oid, attnum in places:
        found |= graph.add(catalog.views_using(conn, [oid], attnum))
        graph.roots.append((relation.name + (f".{column}" if column else ""), oid))
    graph.expand(conn, found)
    return places


def build_plan(
    conn: psycopg.Connection,
    change: str,
    extra_targets: list[str] | None = None,
    with_data: bool = True,
) -> Plan:
    """Work out the full script for a change. Only reads from the database."""
    scanned = scan(change)
    plan = Plan()
    graph = Graph()
    defined: dict[int, Target] = {}
    dropped_by_change: set[int] = set()

    if scanned.sets_search_path:
        plan.warnings.append(
            "the change sets search_path, but names in it were looked up with the search_path "
            "of this connection. Use schema-qualified names to be safe"
        )

    for target in scanned.targets:
        relation = catalog.find_relation(conn, target.relation)
        if relation is None:
            if target.kind != DEFINE:
                plan.warnings.append(f"{target} was not found, so it was skipped")
            continue
        if target.kind == DEFINE:
            if relation.is_view:
                defined[relation.oid] = target
            continue
        if target.kind == RELATION and relation.is_view:
            dropped_by_change.add(relation.oid)
        places = _add_root(conn, graph, relation, target.column)
        if target.kind == COLUMN and not places:
            plan.warnings.append(f"{target} was not found, so it was skipped")
        _warn_other_dependents(conn, plan, places)

    for text in extra_targets or []:
        _add_root(conn, graph, *resolve_name(conn, text))

    if not scanned.targets and not extra_targets:
        raise PgrestackError(
            "Found no ALTER TABLE ... TYPE, DROP or CREATE VIEW in the change. "
            "Name what it touches with --on schema.table.column"
        )

    graph.expand(conn, set(defined))
    _check_blockers(conn, graph.views - dropped_by_change)

    with catalog.empty_search_path(conn):
        views = catalog.load_views(conn, sorted(graph.views))
    order = _creation_order(graph, views)
    _assemble(plan, change, scanned, graph, views, order, defined, dropped_by_change, with_data)
    return plan


def _warn_other_dependents(
    conn: psycopg.Connection, plan: Plan, places: list[tuple[int, int | None]]
) -> None:
    for oid, attnum in places:
        for name, on in catalog.other_dependents(conn, [oid], attnum):
            plan.warnings.append(
                f"{name} depends on {on}. PostgreSQL may refuse the change unless your script "
                "deals with it"
            )


def _check_blockers(conn: psycopg.Connection, oids: set[int]) -> None:
    problems = catalog.unmanageable_views(conn, sorted(oids))
    problems += [f"{name} depends on {on}" for name, on in catalog.other_dependents(conn, [*oids])]
    if problems:
        raise PgrestackError(
            "Cannot safely drop and recreate the dependent views, because:\n"
            + "\n".join(f"  - {p}" for p in problems)
            + "\nDrop these objects first and create them again afterwards."
        )


def _creation_order(graph: Graph, views: dict[int, View]) -> list[View]:
    """Topological order, by name where the order does not matter, so output is stable."""
    waiting = {oid: graph.reads[oid] & views.keys() for oid in views}
    order: list[View] = []
    while waiting:
        ready = sorted((o for o, deps in waiting.items() if not deps), key=lambda o: views[o].name)
        if not ready:
            names = ", ".join(sorted(views[o].name for o in waiting))
            raise PgrestackError(f"Views depend on each other in a circle: {names}")
        for oid in ready:
            order.append(views[oid])
            del waiting[oid]
        for deps in waiting.values():
            deps.difference_update(ready)
    return order


def _assemble(
    plan: Plan,
    change: str,
    scanned: ScanResult,
    graph: Graph,
    views: dict[int, View],
    order: list[View],
    defined: dict[int, Target],
    dropped_by_change: set[int],
    with_data: bool,
) -> None:
    gone = dropped_by_change - defined.keys()

    ours = [view for view in reversed(order) if view.oid not in dropped_by_change]
    # Extra rules can point at any view in the set, so they all go before the first view does.
    if rules := [f"DROP RULE {rule.quoted} ON {v.name}" for v in ours for rule in v.rules]:
        plan.steps.append(Step(DROP, "extra rules", rules))
    for view in ours:
        plan.steps.append(Step(DROP, view.name, [f"DROP {view.sql_kind} {view.name}"]))

    plan.steps.append(Step(CHANGE, "your change", [change.strip()]))

    commented = {name for name in scanned.commented for t in defined.values() if t.relation == name}
    for view in order:
        if view.oid in gone:
            continue
        missing = sorted(views[o].name for o in graph.reads[view.oid] & gone)
        if missing:
            plan.warnings.append(
                f"{view.name} reads {', '.join(missing)}, which the change drops for good"
            )
        if view.oid in defined:
            target = defined[view.oid]
            early = sorted(
                views[o].name for o in graph.reads[view.oid] & views.keys() - defined.keys() - gone
            )
            if early:
                plan.warnings.append(
                    f"the change creates {view.name} at a point where {', '.join(early)} is not "
                    "back yet. If the new definition still reads it, define it in the change too"
                )
            statements = _redefined_metadata(
                plan, view, target, scanned, keep_comment=target.relation not in commented
            )
            plan.redefined[view.name] = view
            title = f"{view.name} (defined by your change)"
        else:
            populate = view.populated and with_data
            statements = create_statements(view, populate) + _indexes(view, view.indexes)
            statements += _privileges(view) + _comment(view, view.sql_kind)
            statements += _column_metadata(view) + _statistics(view)
            plan.restored[view.name] = view
            title = view.name
            if view.materialized and view.populated and not with_data:
                plan.refresh.append(f"REFRESH MATERIALIZED VIEW {view.name}")
        if statements:
            plan.steps.append(Step(RESTORE, title, statements))

    # Rules and triggers may refer to any of the views, so they come last.
    for view in order:
        if view.oid in gone:
            continue
        if view.oid in defined and defined[view.oid].materialized != view.materialized:
            continue
        statements = _rules_and_triggers(view, scanned if view.oid in defined else ScanResult())
        if statements:
            plan.steps.append(Step(RESTORE, f"rules and triggers on {view.name}", statements))


def create_statements(view: View, populate: bool) -> list[str]:
    sql = f"CREATE {view.sql_kind} {view.name}"
    if view.access_method:
        sql += f" USING {view.access_method}"
    if view.options:
        sql += " WITH (" + ", ".join(f"{k}={v}" for k, v in view.options) + ")"
    if view.tablespace:
        sql += f" TABLESPACE {view.tablespace}"
    sql += f" AS\n{view.definition}"
    if view.materialized:
        sql += "\nWITH DATA" if populate else "\nWITH NO DATA"
    return [sql]


def _privileges(view: View, revoke_defaults: bool = True) -> list[str]:
    # ALTER TABLE and GRANT ... ON TABLE work for both kinds of view.
    statements = [f"ALTER TABLE {view.name} OWNER TO {view.owner}"]
    # Default privileges would otherwise hand out access that the old view did not have.
    if revoke_defaults and view.default_grantees:
        statements.append(f"REVOKE ALL ON {view.name} FROM {', '.join(view.default_grantees)}")
    owner_grants = {g.privilege for g in view.grants if g.grantee == view.owner}
    if owner_grants != view.owner_privileges:
        statements.append(f"REVOKE ALL ON {view.name} FROM {view.owner}")
        grants = view.grants
    else:
        grants = [g for g in view.grants if g.grantee != view.owner]
    return statements + _grant_statements(view, grants)


def _grant_statements(view: View, grants: list[Grant], column: str | None = None) -> list[str]:
    grouped: dict[tuple[str, bool], list[str]] = defaultdict(list)
    for grant in grants:
        grouped[grant.grantee, grant.grantable].append(grant.privilege)
    statements = []
    for (grantee, grantable), privileges in grouped.items():
        if column is not None:
            what = ", ".join(f"{p} ({column})" for p in privileges)
        elif set(privileges) == view.owner_privileges:
            what = "ALL"
        else:
            what = ", ".join(privileges)
        suffix = " WITH GRANT OPTION" if grantable else ""
        statements.append(f"GRANT {what} ON {view.name} TO {grantee}{suffix}")
    return statements


def _comment(view: View, sql_kind: str) -> list[str]:
    return [f"COMMENT ON {sql_kind} {view.name} IS {view.comment}"] if view.comment else []


def _column_metadata(view: View) -> list[str]:
    statements = []
    for col in view.columns:
        if col.comment:
            statements.append(f"COMMENT ON COLUMN {view.name}.{col.name} IS {col.comment}")
        alter = f"ALTER {view.sql_kind} {view.name} ALTER COLUMN {col.name}"
        if col.default is not None:
            statements.append(f"{alter} SET DEFAULT {col.default}")
        if col.stats_target is not None:
            statements.append(f"{alter} SET STATISTICS {col.stats_target}")
        statements += _grant_statements(view, col.grants, col.name)
    return statements


def _indexes(view: View, indexes: list[catalog.Index]) -> list[str]:
    statements = []
    for index in indexes:
        statements.append(index.definition)
        if index.tablespace:
            statements.append(f"ALTER INDEX {index.qualified} SET TABLESPACE {index.tablespace}")
        if index.clustered:
            statements.append(f"ALTER MATERIALIZED VIEW {view.name} CLUSTER ON {index.quoted}")
        if index.comment:
            statements.append(f"COMMENT ON INDEX {index.qualified} IS {index.comment}")
    return statements


def _statistics(view: View) -> list[str]:
    statements = []
    for stat in view.statistics:
        statements.append(stat.definition)
        if stat.comment:
            statements.append(f"COMMENT ON STATISTICS {stat.quoted} IS {stat.comment}")
    return statements


def _rules_and_triggers(view: View, already: ScanResult) -> list[str]:
    statements = []
    for kind, objects in (("RULE", view.rules), ("TRIGGER", view.triggers)):
        for obj in objects:
            if kind == "TRIGGER" and obj.name in already.created_triggers:
                continue
            statements.append(obj.definition)
            if obj.comment:
                statements.append(f"COMMENT ON {kind} {obj.quoted} ON {view.name} IS {obj.comment}")
    return statements


def _redefined_metadata(
    plan: Plan, view: View, target: Target, scanned: ScanResult, keep_comment: bool
) -> list[str]:
    """What to carry over to a view whose new definition comes from the change script."""
    statements = _privileges(view, revoke_defaults=not scanned.has_grants)
    if keep_comment:
        statements += _comment(view, "MATERIALIZED VIEW" if target.materialized else "VIEW")
    if target.materialized and view.materialized:
        statements += _indexes(
            view, [i for i in view.indexes if i.name not in scanned.created_indexes]
        )
        statements += _statistics(view)
    elif view.indexes or view.triggers or view.rules or view.statistics:
        if target.materialized != view.materialized:
            plan.warnings.append(
                f"{view.name} changes between a view and a materialized view, so its indexes, "
                "statistics, rules and triggers are not carried over"
            )
    if _column_metadata(view):
        plan.warnings.append(
            f"{view.name} is redefined by the change, so column comments, defaults, statistics "
            "targets and column grants on it are not carried over"
        )
    return statements
