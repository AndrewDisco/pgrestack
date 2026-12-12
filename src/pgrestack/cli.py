from __future__ import annotations

import argparse
import os
import sys

import psycopg

from . import __version__, render, runner
from .errors import PgrestackError
from .plan import Plan, build_plan, explore, resolve_name


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pgrestack",
        description="Change PostgreSQL columns and views that other views depend on.",
    )
    parser.add_argument("--version", action="version", version=f"pgrestack {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    connection = argparse.ArgumentParser(add_help=False)
    connection.add_argument(
        "-d",
        "--dsn",
        default=os.environ.get("DATABASE_URL", ""),
        help="connection string (default: $DATABASE_URL, then the usual PG* variables)",
    )

    change = argparse.ArgumentParser(add_help=False)
    source = change.add_mutually_exclusive_group(required=True)
    source.add_argument("file", nargs="?", help="SQL file with the change, or - for stdin")
    source.add_argument("-c", "--change", metavar="SQL", help="the change as a string")
    change.add_argument(
        "--on",
        action="append",
        default=[],
        metavar="NAME",
        help="also handle views using this table or column, for changes hidden in functions "
        "or DO blocks (repeatable)",
    )
    change.add_argument(
        "--no-data",
        action="store_true",
        help="create materialized views empty and refresh them after the commit",
    )
    change.add_argument(
        "--lock-timeout",
        default="5s",
        metavar="TIME",
        help="give up if a lock takes longer than this, 0 to wait forever (default: %(default)s)",
    )

    deps = commands.add_parser(
        "deps", parents=[connection], help="show which views depend on a table, view or column"
    )
    deps.add_argument("name", help="for example orders, public.orders or public.orders.amount")

    plan = commands.add_parser(
        "plan",
        parents=[connection, change],
        help="print the full migration script without changing anything",
    )
    plan.add_argument("-o", "--output", metavar="FILE", help="write the script to a file")
    plan.add_argument(
        "--no-transaction",
        action="store_true",
        help="leave out BEGIN and COMMIT, for migration tools that add their own",
    )

    commands.add_parser(
        "check",
        parents=[connection, change],
        help="run everything for real, then roll back (takes locks while it runs)",
    )
    commands.add_parser(
        "apply", parents=[connection, change], help="run everything in one transaction and commit"
    )
    return parser


def _read_change(args: argparse.Namespace) -> str:
    if args.change is not None:
        text = args.change
    elif args.file == "-":
        text = sys.stdin.read()
    else:
        with open(args.file, encoding="utf-8-sig") as handle:
            text = handle.read()
    if not text.strip():
        raise PgrestackError("The change is empty")
    return text


def _note(text: str) -> None:
    print(text, file=sys.stderr)


def _warn(plan: Plan) -> None:
    for warning in plan.warnings:
        _note(f"warning: {warning}")


def _deps(args: argparse.Namespace, conn: psycopg.Connection) -> None:
    conn.read_only = True
    graph = explore(conn, *resolve_name(conn, args.name))
    names = {
        oid: (name, kind)
        for oid, name, kind in conn.execute(
            """
            SELECT c.oid, format('%%I.%%I', n.nspname, c.relname), c.relkind::text
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.oid = ANY(%s::oid[])
            """,
            (sorted(graph.views),),
        )
    }
    print(render.tree(graph, names), end="")


def _plan(args: argparse.Namespace, conn: psycopg.Connection) -> None:
    conn.read_only = True
    plan = build_plan(conn, _read_change(args), args.on, with_data=not args.no_data)
    _warn(plan)
    text = render.script(plan, not args.no_transaction, args.lock_timeout)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as handle:
            handle.write(text)
        _note(f"Wrote {args.output}, {len(plan.restored)} views to recreate")
    else:
        print(text, end="")


def _run(args: argparse.Namespace, conn: psycopg.Connection) -> None:
    change = _read_change(args)
    conn.execute("SELECT set_config('lock_timeout', %s, true)", (args.lock_timeout,))
    plan = build_plan(conn, change, args.on, with_data=not args.no_data)
    _warn(plan)
    report = runner.execute(conn, plan)
    commit = args.command == "apply"
    if commit:
        conn.commit()
    else:
        conn.rollback()

    for view, column, old, new in report.type_changes:
        print(f"{view}.{column}: {old} -> {new}")
    summary = f"{report.restored} views recreated"
    if report.redefined:
        summary += f", {report.redefined} redefined by the change"
    print(("Done: " if commit else "Check passed, rolled back: ") + summary)

    if commit and plan.refresh:
        conn.autocommit = True
        for statement in plan.refresh:
            _note(statement)
            try:
                conn.execute(statement.encode())
            except psycopg.Error as exc:
                raise PgrestackError(
                    f"The change was committed, but a refresh failed: {exc}\n"
                    "Run the remaining refreshes yourself:\n"
                    + "\n".join(f"{s};" for s in plan.refresh[plan.refresh.index(statement) :])
                ) from exc


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    handler = {"deps": _deps, "plan": _plan, "check": _run, "apply": _run}[args.command]
    try:
        conn = psycopg.connect(args.dsn, application_name="pgrestack", client_encoding="utf8")
        # Closing without a commit rolls back, which is what we want on every error path.
        try:
            handler(args, conn)
        finally:
            conn.close()
    except (PgrestackError, psycopg.Error, OSError, UnicodeDecodeError) as exc:
        _note(f"error: {exc}")
        return 1
    return 0
