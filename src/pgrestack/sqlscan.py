"""A small scanner that works out what a change script is going to touch.

This is not a SQL parser. It tokenizes well enough to never be fooled by strings,
comments, or dollar quoting, then recognises the handful of statements that run into
view dependencies. Anything it does not recognise is left alone, and the user can
name targets explicitly with --on.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .errors import PgrestackError

COLUMN = "column"  # a column is retyped or dropped
RELATION = "relation"  # a whole relation is dropped
DEFINE = "define"  # a view or materialized view is (re)defined

_TOKEN = re.compile(
    r"""
      (?P<space>\s+)
    | (?P<line_comment>--[^\n]*)
    | (?P<block_comment>/\*)
    | (?P<dollar>\$(?:[A-Za-z_\u0080-￿][\w\u0080-￿]*)?\$)
    | (?P<estring>[eE]'(?:[^'\\]|\\.|'')*')
    | (?P<string>'(?:[^']|'')*')
    | (?P<quoted>"(?:[^"]|"")+")
    | (?P<word>[A-Za-z_\u0080-￿][\w$\u0080-￿]*)
    | (?P<number>\d[\w.]*)
    | (?P<punct>.)
    """,
    re.VERBOSE | re.DOTALL,
)


@dataclass(frozen=True)
class Token:
    kind: str  # word, quoted, string, number, punct
    value: str  # words are lower-cased, quoted identifiers are unquoted

    def is_word(self, *words: str) -> bool:
        return self.kind == "word" and self.value in words

    def is_punct(self, char: str) -> bool:
        return self.kind == "punct" and self.value == char

    @property
    def is_ident(self) -> bool:
        return self.kind in ("word", "quoted")


@dataclass(frozen=True)
class Target:
    kind: str
    relation: tuple[str, ...]  # ("orders",) or ("public", "orders")
    column: str | None = None
    materialized: bool = False  # only meaningful for DEFINE

    def __str__(self) -> str:
        parts = self.relation + ((self.column,) if self.column else ())
        return ".".join(parts)


@dataclass
class ScanResult:
    targets: list[Target] = field(default_factory=list)
    # Objects the script creates itself, so that we do not create them a second time.
    created_indexes: set[str] = field(default_factory=set)
    created_triggers: set[str] = field(default_factory=set)
    commented: set[tuple[str, ...]] = field(default_factory=set)
    dropped_functions: set[tuple[str, ...]] = field(default_factory=set)
    dropped_policies: set[tuple[str, tuple[str, ...]]] = field(default_factory=set)  # name, table
    has_grants: bool = False
    sets_search_path: bool = False


def tokenize(sql: str) -> list[Token]:
    tokens: list[Token] = []
    pos = 0
    while pos < len(sql):
        match = _TOKEN.match(sql, pos)
        assert match is not None  # the punct branch matches any character
        kind, text = match.lastgroup, match.group()
        pos = match.end()
        if kind in ("space", "line_comment"):
            continue
        if kind == "block_comment":
            pos = _skip_block_comment(sql, pos)
        elif kind == "dollar":
            end = sql.find(text, pos)
            if end < 0:
                raise PgrestackError(f"Unterminated dollar-quoted string starting with {text}")
            tokens.append(Token("string", sql[pos:end]))
            pos = end + len(text)
        elif kind == "word":
            tokens.append(Token("word", _fold(text)))
        elif kind == "quoted":
            tokens.append(Token("quoted", text[1:-1].replace('""', '"')))
        elif kind in ("string", "estring"):
            tokens.append(Token("string", text))
        elif kind == "punct" and text in "'\"":
            raise PgrestackError("Unterminated quote in the change script")
        else:
            tokens.append(Token(kind or "punct", text))
    return tokens


def _fold(word: str) -> str:
    """Lower-case ASCII only, which is what PostgreSQL does in UTF-8 databases."""
    return re.sub("[A-Z]+", lambda m: m.group().lower(), word)


def _skip_block_comment(sql: str, pos: int) -> int:
    depth = 1
    for match in re.compile(r"/\*|\*/").finditer(sql, pos):
        depth += 1 if match.group() == "/*" else -1
        if depth == 0:
            return match.end()
    raise PgrestackError("Unterminated /* comment in the change script")


def split_statements(tokens: list[Token]) -> list[list[Token]]:
    statements: list[list[Token]] = []
    current: list[Token] = []
    atomic_depth = 0  # inside a BEGIN ATOMIC ... END function body
    for i, token in enumerate(tokens):
        if token.is_punct(";") and atomic_depth == 0:
            if current:
                statements.append(current)
            current = []
            continue
        if atomic_depth:
            if token.is_word("case"):
                atomic_depth += 1
            elif token.is_word("end"):
                atomic_depth -= 1
        elif current and token.is_word("begin"):
            if i + 1 < len(tokens) and tokens[i + 1].is_word("atomic"):
                atomic_depth = 1
        current.append(token)
    if current:
        statements.append(current)
    return statements


class _Cursor:
    def __init__(self, tokens: list[Token]):
        self.tokens = tokens
        self.pos = 0

    def peek(self) -> Token | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def accept(self, *words: str) -> bool:
        """Consume the given words if they all come next, in order."""
        chunk = self.tokens[self.pos : self.pos + len(words)]
        if len(chunk) == len(words) and all(
            t.is_word(w) for t, w in zip(chunk, words, strict=True)
        ):
            self.pos += len(words)
            return True
        return False

    def accept_punct(self, char: str) -> bool:
        token = self.peek()
        if token and token.is_punct(char):
            self.pos += 1
            return True
        return False

    def ident(self) -> str | None:
        token = self.peek()
        if token and token.is_ident:
            self.pos += 1
            return token.value
        return None

    def name(self) -> tuple[str, ...] | None:
        first = self.ident()
        if first is None:
            return None
        parts = [first]
        while self.accept_punct("."):
            part = self.ident()
            if part is None:
                return None
            parts.append(part)
        return tuple(parts)


def scan(sql: str) -> ScanResult:
    result = ScanResult()
    for statement in split_statements(tokenize(sql)):
        _scan_statement(statement, result)
    result.targets = list(dict.fromkeys(result.targets))
    return result


def _scan_statement(tokens: list[Token], result: ScanResult) -> None:
    if tokens[0].is_word("begin", "start", "commit", "end", "rollback", "abort"):
        raise PgrestackError(
            f"The change script contains {tokens[0].value.upper()}. "
            "Remove transaction control statements, pgrestack adds its own transaction."
        )
    if tokens[0].is_punct("\\"):
        raise PgrestackError("The change script contains a psql backslash command, use plain SQL.")

    cur = _Cursor(tokens)
    if cur.accept("alter"):
        if cur.accept("table") or cur.accept("foreign", "table"):
            _scan_alter_table(cur, result)
    elif cur.accept("drop"):
        _scan_drop(cur, result)
    elif cur.accept("create"):
        _scan_create(cur, result)
    elif cur.accept("comment", "on"):
        if cur.accept("view") or cur.accept("materialized", "view"):
            if name := cur.name():
                result.commented.add(name)
    elif cur.accept("grant") or cur.accept("revoke"):
        result.has_grants = True
    elif cur.accept("set"):
        if not cur.accept("local"):
            cur.accept("session")
        result.sets_search_path |= cur.accept("search_path")


def _scan_alter_table(cur: _Cursor, result: ScanResult) -> None:
    cur.accept("if", "exists")
    cur.accept("only")
    relation = cur.name()
    if relation is None:
        return
    cur.accept_punct("*")
    for action in _split_commas(cur.tokens[cur.pos :]):
        act = _Cursor(action)
        if act.accept("alter"):
            act.accept("column")
            column = act.ident()
            if column and (act.accept("type") or act.accept("set", "data", "type")):
                result.targets.append(Target(COLUMN, relation, column))
        elif act.accept("drop"):
            if act.accept("constraint"):
                continue
            act.accept("column")
            act.accept("if", "exists")
            if column := act.ident():
                result.targets.append(Target(COLUMN, relation, column))


def _scan_drop(cur: _Cursor, result: ScanResult) -> None:
    if cur.accept("policy"):
        cur.accept("if", "exists")
        policy = cur.ident()
        if policy and cur.accept("on") and (table := cur.name()):
            result.dropped_policies.add((policy, table))
        return
    if cur.accept("function") or cur.accept("procedure") or cur.accept("routine"):
        cur.accept("if", "exists")
        for item in _split_commas(cur.tokens[cur.pos :]):
            if name := _Cursor(item).name():
                result.dropped_functions.add(name)
        return
    if not (
        cur.accept("table")
        or cur.accept("view")
        or cur.accept("materialized", "view")
        or cur.accept("foreign", "table")
    ):
        return
    cur.accept("if", "exists")
    while name := cur.name():
        result.targets.append(Target(RELATION, name))
        if not cur.accept_punct(","):
            break


def _scan_create(cur: _Cursor, result: ScanResult) -> None:
    cur.accept("or", "replace")
    if cur.accept("unique", "index") or cur.accept("index"):
        cur.accept("concurrently")
        cur.accept("if", "not", "exists")
        token = cur.peek()
        if token and not token.is_word("on") and (name := cur.ident()):
            result.created_indexes.add(name)
        return
    if cur.accept("constraint", "trigger") or cur.accept("trigger"):
        if name := cur.ident():
            result.created_triggers.add(name)
        return
    cur.accept("recursive")
    materialized = cur.accept("materialized", "view")
    if materialized or cur.accept("view"):
        cur.accept("if", "not", "exists")
        if name := cur.name():
            result.targets.append(Target(DEFINE, name, materialized=materialized))


def _split_commas(tokens: list[Token]) -> list[list[Token]]:
    parts: list[list[Token]] = [[]]
    depth = 0
    for token in tokens:
        if token.kind == "punct" and token.value in "([":
            depth += 1
        elif token.kind == "punct" and token.value in ")]":
            depth -= 1
        if depth == 0 and token.is_punct(","):
            parts.append([])
        else:
            parts[-1].append(token)
    return [p for p in parts if p]


def parse_name(text: str) -> tuple[str, ...]:
    """Parse a dotted name such as public.orders or "My Schema".orders.amount."""
    cur = _Cursor(tokenize(text))
    name = cur.name()
    if name is None or cur.peek() is not None or len(name) > 3:
        raise PgrestackError(f"Not a valid object name: {text}")
    return name
