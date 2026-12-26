"""Execute a plan in one transaction and check that nothing was lost."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import psycopg

from . import catalog
from .catalog import Function, Policy, View
from .errors import PgrestackError
from .plan import CHANGE, Plan, Step


@dataclass
class Report:
    # (view, column, old type, new type)
    type_changes: list[tuple[str, str, str, str]] = field(default_factory=list)


def execute(conn: psycopg.Connection, plan: Plan) -> Report:
    """Run the plan in the current transaction. The caller commits or rolls back."""
    for step in plan.steps:
        for statement in step.statements:
            try:
                conn.execute(statement.encode())
            except psycopg.Error as exc:
                raise PgrestackError(_explain(step, statement, exc)) from exc
    return verify(conn, plan)


def _explain(step: Step, statement: str, exc: psycopg.Error) -> str:
    where = "your change" if step.phase == CHANGE else f"{step.phase} step for {step.title}"
    lines = [f"Failed in {where}: {exc.diag.message_primary or exc}"]
    if exc.diag.message_detail:
        lines.append(f"Detail: {exc.diag.message_detail}")
    if exc.diag.message_hint:
        lines.append(f"Hint: {exc.diag.message_hint}")
    if step.phase != CHANGE:
        lines.append(f"Statement:\n{statement}")
        if step.kind != catalog.RELATION:
            lines.append(
                "It depends on a view that is being recreated and no longer fits after your "
                "change. Drop it in a separate step first, then create its new version afterwards."
            )
        elif exc.sqlstate == "42703":  # undefined_column
            lines.append(
                "The view uses a column that is gone after your change. "
                "Add a CREATE VIEW with its new definition to the change."
            )
    lines.append("Nothing was changed, the transaction was rolled back.")
    return "\n".join(lines)


def verify(conn: psycopg.Connection, plan: Plan) -> Report:
    """Compare what was recreated with the snapshot and refuse to go on if anything differs."""
    report = Report()
    after = _load_by_name(conn, [*plan.restored, *plan.redefined])
    problems = [
        f"{name}: missing after the change"
        for name in (*plan.restored, *plan.redefined)
        if name not in after
    ]
    skip_populated = {r.removeprefix("REFRESH MATERIALIZED VIEW ") for r in plan.refresh}
    for name, old in plan.restored.items():
        if new := after.get(name):
            before_state, after_state = _fingerprint(old), _fingerprint(new)
            if name in skip_populated:
                del before_state["populated state"], after_state["populated state"]
            problems += _differences(name, before_state, after_state)
    with catalog.empty_search_path(conn):
        functions = catalog.load_functions(conn, catalog.find_functions(conn, [*plan.functions]))
        policies = catalog.load_policies(conn, catalog.find_policies(conn, [*plan.policies]))
    problems += _compare(plan.functions, functions.values(), _function_fingerprint)
    problems += _compare(plan.policies, policies.values(), _policy_fingerprint)
    if problems:
        raise PgrestackError(
            "The recreated objects do not match the originals:\n"
            + "\n".join(f"  - {p}" for p in problems)
            + "\nNothing was changed, the transaction was rolled back."
        )

    for name, old in {**plan.restored, **plan.redefined}.items():
        old_types = {c.name: c.type for c in old.columns}
        for col in after[name].columns:
            before = old_types.get(col.name)
            if before and before != col.type:
                report.type_changes.append((name, col.name, before, col.type))
    return report


def _compare(before: dict[str, Any], after: Iterable[Any], fingerprint: Callable) -> list[str]:
    found = {item.name: item for item in after}
    problems = []
    for name, old in before.items():
        if name in found:
            problems += _differences(name, fingerprint(old), fingerprint(found[name]))
        else:
            problems.append(f"{name}: missing after the change")
    return problems


def _differences(name: str, before: dict[str, object], after: dict[str, object]) -> list[str]:
    return [
        f"{name}: {aspect} would change from {before[aspect]} to {after[aspect]}"
        for aspect in before
        if before[aspect] != after[aspect]
    ]


def _load_by_name(conn: psycopg.Connection, names: list[str]) -> dict[str, View]:
    rows = conn.execute(
        """
        SELECT c.oid FROM unnest(%s::text[]) AS n(name)
        JOIN pg_class c ON c.oid = to_regclass(n.name)
        WHERE c.relkind IN ('v', 'm')
        """,
        (names,),
    ).fetchall()
    with catalog.empty_search_path(conn):
        views = catalog.load_views(conn, [r[0] for r in rows])
    return {view.name: view for view in views.values()}


def _fingerprint(view: View) -> dict[str, object]:
    """Everything that has to survive. Types and query text may legitimately differ."""
    return {
        "kind": view.sql_kind,
        "owner": view.owner,
        "options": sorted(view.options),
        "tablespace": view.tablespace,
        "access method": view.access_method,
        "populated state": view.populated,
        "comment": view.comment,
        "privileges": sorted(view.grants),
        "columns": [c.name for c in view.columns],
        "column comments": {c.name: c.comment for c in view.columns if c.comment},
        "column defaults": [c.name for c in view.columns if c.default is not None],
        "column statistics": {
            c.name: c.stats_target for c in view.columns if c.stats_target is not None
        },
        "column privileges": {c.name: sorted(c.grants) for c in view.columns if c.grants},
        "indexes": [(i.name, i.clustered, i.tablespace, i.comment) for i in view.indexes],
        "triggers": [(t.name, t.comment) for t in view.triggers],
        "rules": [(r.name, r.comment) for r in view.rules],
        "statistics objects": [(s.quoted, s.comment) for s in view.statistics],
    }


def _function_fingerprint(function: Function) -> dict[str, object]:
    # A parsed body is printed with casts that may legitimately differ after a type change.
    return {
        "definition": function.definition.removesuffix(function.body or ""),
        "kind of body": "text" if function.body is None else "parsed",
        "owner": function.owner,
        "privileges": sorted(function.grants),
        "comment": function.comment,
        "extension dependencies": function.extensions,
    }


def _policy_fingerprint(policy: Policy) -> dict[str, object]:
    """The expressions may legitimately differ, like the query of a view."""
    return {
        "permissive": policy.permissive,
        "command": policy.command,
        "roles": policy.roles,
        "has USING": policy.using is not None,
        "has WITH CHECK": policy.check is not None,
        "comment": policy.comment,
    }
