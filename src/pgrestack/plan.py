"""Turn a change script plus the catalog snapshot into an ordered list of statements."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

import psycopg

from . import catalog
from .catalog import FUNCTION, POLICY, Function, Grant, Policy, Ref, Relation, View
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
    kind: str = catalog.RELATION


@dataclass
class Plan:
    steps: list[Step] = field(default_factory=list)
    # Run after commit: matviews that were created empty to keep the transaction short.
    refresh: list[str] = field(default_factory=list)
    restored: dict[str, View] = field(default_factory=dict)  # recreated from the snapshot
    redefined: dict[str, View] = field(default_factory=dict)  # recreated by the change script
    functions: dict[str, Function] = field(default_factory=dict)
    policies: dict[str, Policy] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        """For example "3 views, 1 function"."""
        parts = [_count(len(self.restored), "view", "views")]
        if self.functions:
            parts.append(_count(len(self.functions), "function", "functions"))
        if self.policies:
            parts.append(_count(len(self.policies), "policy", "policies"))
        return ", ".join(parts)


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


@dataclass
class Graph:
    """Views, functions and policies reachable from the targets, and how they hang together."""

    roots: list[tuple[str, Ref]] = field(default_factory=list)  # (label, object)
    # object -> what uses it. Roots that are columns only list what uses that column.
    users: dict[Ref, set[Ref]] = field(default_factory=lambda: defaultdict(set))
    # object -> what has to exist before it can be created
    needs: dict[Ref, set[Ref]] = field(default_factory=lambda: defaultdict(set))
    members: set[Ref] = field(default_factory=set)

    def add(self, edges: list[tuple[Ref, Ref, bool]]) -> set[Ref]:
        for used, user, needed_first in edges:
            self.users[used].add(user)
            if needed_first:
                self.needs[user].add(used)
        return {user for _, user, _ in edges}

    def expand(self, conn: psycopg.Connection, start: set[Ref]) -> None:
        frontier = start - self.members
        self.members |= start
        while frontier:
            found = self.add(catalog.users_of(conn, frontier))
            frontier = found - self.members
            self.members |= found

    def oids(self, kind: str) -> list[int]:
        return sorted(ref.oid for ref in self.members if ref.kind == kind)


@dataclass
class Snapshot:
    """The definition and metadata of every member of a graph."""

    views: dict[int, View]
    functions: dict[int, Function]
    policies: dict[int, Policy]

    def __getitem__(self, ref: Ref) -> View | Function | Policy:
        if ref.kind == FUNCTION:
            return self.functions[ref.oid]
        if ref.kind == POLICY:
            return self.policies[ref.oid]
        return self.views[ref.oid]


def load(conn: psycopg.Connection, graph: Graph) -> Snapshot:
    with catalog.empty_search_path(conn):
        return Snapshot(
            catalog.load_views(conn, graph.oids(catalog.RELATION)),
            catalog.load_functions(conn, graph.oids(FUNCTION)),
            catalog.load_policies(conn, graph.oids(POLICY)),
        )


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
    found: set[Ref] = set()
    for oid, attnum in places:
        root = _view(oid)
        edges = catalog.users_of(conn, [root], attnum)
        if not relation.is_view:
            # Functions and policies that use a table directly are up to the change itself.
            edges = [edge for edge in edges if edge[1].kind == catalog.RELATION]
        found |= graph.add(edges)
        graph.roots.append((relation.name + (f".{column}" if column else ""), root))
    graph.expand(conn, found)
    return places


def _view(oid: int) -> Ref:
    return Ref(catalog.RELATION, oid)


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
    places: list[tuple[int, int | None]] = []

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
        found = _add_root(conn, graph, relation, target.column)
        if target.kind == COLUMN and not found:
            plan.warnings.append(f"{target} was not found, so it was skipped")
        places += found

    for text in extra_targets or []:
        _add_root(conn, graph, *resolve_name(conn, text))

    if not scanned.targets and not extra_targets:
        raise PgrestackError(
            "Found no ALTER TABLE ... TYPE, DROP or CREATE VIEW in the change. "
            "Name what it touches with --on schema.table.column"
        )

    graph.expand(conn, {_view(oid) for oid in defined})
    _warn_other_dependents(conn, plan, graph, places)
    _check_blockers(conn, graph, dropped_by_change)

    snapshot = load(conn, graph)
    _check_drops(conn, scanned, snapshot)
    order = _creation_order(graph, snapshot)
    _assemble(plan, change, scanned, graph, snapshot, order, defined, dropped_by_change, with_data)
    return plan


def _warn_other_dependents(
    conn: psycopg.Connection, plan: Plan, graph: Graph, places: list[tuple[int, int | None]]
) -> None:
    for oid, attnum in places:
        for name, on in catalog.other_dependents(conn, [_view(oid)], graph.members, attnum):
            plan.warnings.append(
                f"{name} depends on {on}. PostgreSQL may refuse the change unless your script "
                "deals with it"
            )


def _check_blockers(conn: psycopg.Connection, graph: Graph, dropped_by_change: set[int]) -> None:
    ours = graph.members - {_view(oid) for oid in dropped_by_change}
    problems = catalog.unmanageable_views(
        conn, sorted(ref.oid for ref in ours if ref.kind == catalog.RELATION)
    )
    problems += [
        f"{name} depends on {on}"
        for name, on in catalog.other_dependents(conn, ours, graph.members)
    ]
    if problems:
        raise PgrestackError(
            "Cannot safely drop and recreate the dependent views, because:\n"
            + "\n".join(f"  - {p}" for p in problems)
            + "\nDrop these objects first and create them again afterwards."
        )


def _check_drops(conn: psycopg.Connection, scanned: ScanResult, snapshot: Snapshot) -> None:
    """Refuse to bring back a function or policy that the change wants to get rid of."""
    problems = [
        f"it drops the function {function.name}"
        for function in snapshot.functions.values()
        for name in scanned.dropped_functions
        if name in ((function.bare_name,), (function.schema, function.bare_name))
    ]
    for bare_name, table in scanned.dropped_policies:
        relation = catalog.find_relation(conn, table)
        problems += [
            f"it drops the policy {policy.name}"
            for policy in snapshot.policies.values()
            if relation and relation.oid == policy.table_oid and bare_name == policy.bare_name
        ]
    if problems:
        raise PgrestackError(
            "The change conflicts with objects that pgrestack would drop and recreate:\n"
            + "\n".join(f"  - {p}" for p in sorted(problems))
            + "\nDrop them in a separate step before this change."
        )


def _creation_order(graph: Graph, snapshot: Snapshot) -> list[Ref]:
    """Topological order, by name where the order does not matter, so output is stable.

    Materialized views wait for everything that does not need them. Filling one runs its query,
    which can be affected by policies and by functions whose text bodies PostgreSQL does not
    track, so those should be back by then.
    """
    waiting = {ref: graph.needs[ref] & graph.members for ref in graph.members}
    order: list[Ref] = []
    while waiting:
        ready = [ref for ref, needs in waiting.items() if not needs]
        if not ready:
            names = ", ".join(sorted(snapshot[ref].name for ref in waiting))
            raise PgrestackError(f"These objects depend on each other in a circle: {names}")
        ready = [ref for ref in ready if not _is_matview(snapshot[ref])] or ready
        ready.sort(key=lambda ref: snapshot[ref].name)
        for ref in ready:
            order.append(ref)
            del waiting[ref]
        for needs in waiting.values():
            needs.difference_update(ready)
    return order


def _is_matview(item: View | Function | Policy) -> bool:
    return isinstance(item, View) and item.materialized


def _assemble(
    plan: Plan,
    change: str,
    scanned: ScanResult,
    graph: Graph,
    snapshot: Snapshot,
    order: list[Ref],
    defined: dict[int, Target],
    dropped_by_change: set[int],
    with_data: bool,
) -> None:
    gone = {_view(oid) for oid in dropped_by_change - defined.keys()}
    in_change = {_view(oid) for oid in defined}
    views = [snapshot.views[ref.oid] for ref in order if ref.kind == catalog.RELATION]

    ours = [ref for ref in reversed(order) if ref not in map(_view, dropped_by_change)]
    # Extra rules can point at anything in the set, so they all go before the first drop.
    if rules := [
        f"DROP RULE {rule.quoted} ON {v.name}"
        for v in reversed(views)
        if v.oid not in dropped_by_change
        for rule in v.rules
    ]:
        plan.steps.append(Step(DROP, "extra rules", rules))
    for ref in ours:
        item = snapshot[ref]
        kind = "POLICY" if isinstance(item, Policy) else item.sql_kind
        plan.steps.append(Step(DROP, item.name, [f"DROP {kind} {item.name}"], ref.kind))

    plan.steps.append(Step(CHANGE, "your change", [change.strip()]))

    commented = {name for name in scanned.commented for t in defined.values() if t.relation == name}
    for ref in order:
        if ref in gone:
            continue
        item = snapshot[ref]
        missing = sorted(snapshot[r].name for r in graph.needs[ref] & gone)
        if missing:
            plan.warnings.append(
                f"{item.name} reads {', '.join(missing)}, which the change drops for good"
            )
        title = item.name
        if isinstance(item, Function):
            statements = _function_statements(item)
            plan.functions[item.name] = item
        elif isinstance(item, Policy):
            statements = _policy_statements(item)
            plan.policies[item.name] = item
        elif ref in in_change:
            target = defined[item.oid]
            early = sorted(
                snapshot[r].name for r in graph.needs[ref] & graph.members - in_change - gone
            )
            if early:
                plan.warnings.append(
                    f"the change creates {item.name} at a point where {', '.join(early)} is not "
                    "back yet. If the new definition still reads it, define it in the change too"
                )
            statements = _redefined_metadata(
                plan, item, target, scanned, keep_comment=target.relation not in commented
            )
            plan.redefined[item.name] = item
            title = f"{item.name} (defined by your change)"
        else:
            populate = item.populated and with_data
            statements = create_statements(item, populate) + _indexes(item, item.indexes)
            statements += _privileges(item) + _comment(item, item.sql_kind)
            statements += _column_metadata(item) + _statistics(item)
            plan.restored[item.name] = item
            if item.materialized and item.populated and not with_data:
                plan.refresh.append(f"REFRESH MATERIALIZED VIEW {item.name}")
        if statements:
            plan.steps.append(Step(RESTORE, title, statements, ref.kind))

    # Rules and triggers may refer to any of the views, so they come last.
    for view in views:
        if _view(view.oid) in gone:
            continue
        if view.oid in defined and defined[view.oid].materialized != view.materialized:
            continue
        statements = _rules_and_triggers(view, scanned if view.oid in defined else ScanResult())
        if statements:
            plan.steps.append(Step(RESTORE, f"rules and triggers on {view.name}", statements))


def _function_statements(function: Function) -> list[str]:
    # Without OR REPLACE, so that a function created by the change is never overwritten.
    create = function.definition.replace("CREATE OR REPLACE ", "CREATE ", 1)
    statements = [create]
    if function.body is None:
        # Text bodies were written for some other search_path, so checking them here could fail.
        statements = [
            "SET LOCAL check_function_bodies = off",
            create,
            f"SET LOCAL check_function_bodies = {function.check_bodies}",
        ]
    target = f"{function.sql_kind} {function.name}"
    statements += _function_privileges(function)
    if function.comment:
        statements.append(f"COMMENT ON {target} IS {function.comment}")
    statements += [f"ALTER {target} DEPENDS ON EXTENSION {e}" for e in function.extensions]
    return statements


def _function_privileges(function: Function) -> list[str]:
    target = f"{function.sql_kind} {function.name}"
    statements = [f"ALTER {target} OWNER TO {function.owner}"]
    public = any(g.grantee == "PUBLIC" for g in function.grants)
    owner_grants = [g for g in function.grants if g.grantee == function.owner]
    usual_owner = owner_grants == [Grant(function.owner, "EXECUTE", False)]

    # Take away what a new function gets by default and the old one did not have.
    revoke = list(function.default_grantees)
    if not public and "PUBLIC" not in revoke:
        revoke.append("PUBLIC")
    if not usual_owner:
        revoke.append(function.owner)
    if revoke:
        statements.append(f"REVOKE ALL ON {target} FROM {', '.join(revoke)}")
    for grant in function.grants:
        if grant.grantee == function.owner and usual_owner:
            continue
        if grant.grantee == "PUBLIC" and not function.has_default_acl:
            continue
        suffix = " WITH GRANT OPTION" if grant.grantable else ""
        statements.append(f"GRANT EXECUTE ON {target} TO {grant.grantee}{suffix}")
    return statements


def _policy_statements(policy: Policy) -> list[str]:
    create = f"CREATE POLICY {policy.name}"
    if not policy.permissive:
        create += " AS RESTRICTIVE"
    create += f" FOR {policy.command} TO {', '.join(policy.roles)}"
    if policy.using is not None:
        create += f"\n  USING ({policy.using})"
    if policy.check is not None:
        create += f"\n  WITH CHECK ({policy.check})"
    statements = [create]
    if policy.comment:
        statements.append(f"COMMENT ON POLICY {policy.name} IS {policy.comment}")
    return statements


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
