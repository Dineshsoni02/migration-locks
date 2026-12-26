"""Splits SQL text into statements, following the rules psql uses.

A statement ends at a semicolon, unless that semicolon is inside a string, a quoted
name, a comment, parentheses or a function body written as BEGIN ATOMIC ... END.
"""

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

from migration_locks.errors import InputError

_TOKEN = re.compile(
    r"""
      (?P<space>\s++|--[^\n]*+)
    | (?P<comment>/\*)
    | (?P<string>[eE]'(?:[^'\\]|\\.|'')*+'
        | (?:[uU]&|[bBxXnN])?'(?:[^']|'')*+'
        | \$(?P<tag>(?:[^\W\d]\w*+)?)\$.*?\$(?P=tag)\$)
    | (?P<name>(?:[uU]&)?"(?:[^"]|"")*+")
    | (?P<word>[^\W\d][\w$]*+)
    | (?P<number>(?:\d[\d_]*+(?:\.(?!\.)[\d_]*+)?|\.\d[\d_]*+)(?:[eE][+-]?\d++)?+)
    | (?P<symbol>[^'"$]|\$(?!(?:[^\W\d]\w*+)?\$))
    """,
    re.VERBOSE | re.DOTALL,
)
_COMMENT_EDGE = re.compile(r"/\*|\*/")
_DEPTH = {"(": 1, "[": 1, ")": -1, "]": -1}
_TRANSACTION_WORDS = {
    "BEGIN", "START", "COMMIT", "END", "ROLLBACK", "ABORT", "SAVEPOINT", "RELEASE",
}  # fmt: skip


class SqlTextError(InputError):
    """The text can't be split into statements."""


@dataclass(frozen=True)
class Token:
    kind: str
    text: str
    start: int
    end: int

    @property
    def keyword(self) -> str:
        """The word in capitals, or an empty string for anything that isn't a bare word."""
        return self.text.upper() if self.kind == "word" else ""


@dataclass(frozen=True)
class Statement:
    text: str
    line: int
    tokens: tuple[Token, ...] = field(repr=False, compare=False)

    @property
    def controls_transaction(self) -> bool:
        return self.tokens[0].keyword in _TRANSACTION_WORDS

    def cut(self, tokens: Sequence[Token]) -> str:
        """Return the text from the first of these tokens to the last."""
        return self.text[tokens[0].start : tokens[-1].end] if tokens else ""


def split(sql: str) -> list[Statement]:
    """Return the statements of a script in order, without the semicolons between them."""
    statements: list[Statement] = []
    current: list[Token] = []
    for token in _tokens(sql):
        if token.text == ";" and token.kind == "symbol" and not _is_open(current):
            if current:
                statements.append(_statement(sql, current))
            current = []
        else:
            current.append(token)
    if current:
        statements.append(_statement(sql, current))
    return statements


def created_tables(sql: str) -> list[str]:
    """Return the names in CREATE TABLE statements as they are written, without partitions."""
    names: list[str] = []
    for statement in split(sql):
        words = [token.keyword for token in statement.tokens]
        if words[0] != "CREATE" or "TABLE" not in words[:3]:
            continue
        if {"TEMP", "TEMPORARY", "FOREIGN"} & set(words[:3]):
            continue
        position = words.index("TABLE") + 1
        if words[position : position + 3] == ["IF", "NOT", "EXISTS"]:
            position += 3
        name, after = read_name(statement.tokens, position)
        if name and words[after : after + 2] != ["PARTITION", "OF"]:
            names.append(name)
    return names


def read_name(tokens: Sequence[Token], position: int) -> tuple[str, int]:
    """Read a possibly qualified name and return it with the position after it."""
    parts: list[str] = []
    while position < len(tokens) and tokens[position].kind in ("word", "name"):
        parts.append(tokens[position].text)
        position += 1
        if position + 1 < len(tokens) and tokens[position].text == ".":
            position += 1
        else:
            break
    return ".".join(parts), position


def conjuncts(condition: str) -> list[Statement]:
    """Split a condition at its outermost ANDs, so that every part can be judged alone.

    The condition has to come from Postgres, which writes BETWEEN as two comparisons.
    """
    [whole] = split(condition)
    tokens = whole.tokens
    while tokens[0].text == "(" and _closing(tokens, 0) == len(tokens) - 1:
        tokens = tokens[1:-1]
    parts: list[list[Token]] = [[]]
    position = 0
    while position < len(tokens):
        token = tokens[position]
        end = _closing(tokens, position) if token.text == "(" else position
        if token.keyword == "OR":
            return [whole]
        if token.keyword == "AND":
            parts.append([])
        else:
            parts[-1].extend(tokens[position : end + 1])
        position = end + 1
    if len(parts) == 1:
        return [whole]
    return [part for tokens in parts for part in conjuncts(whole.cut(tokens))]


def split_at_commas(tokens: Sequence[Token]) -> list[list[Token]]:
    """Split a list such as the actions of ALTER TABLE, but not inside parentheses."""
    parts: list[list[Token]] = [[]]
    depth = 0
    for token in tokens:
        depth += _DEPTH.get(token.text, 0)
        if token.text == "," and depth == 0:
            parts.append([])
        else:
            parts[-1].append(token)
    return parts


def _closing(tokens: Sequence[Token], opening: int) -> int:
    """Find the parenthesis that closes the one at this position."""
    depth = 0
    for position in range(opening, len(tokens)):
        depth += _DEPTH.get(tokens[position].text, 0)
        if depth == 0:
            return position
    return len(tokens)


def _statement(sql: str, tokens: list[Token]) -> Statement:
    start, end = tokens[0].start, tokens[-1].end
    line = sql.count("\n", 0, start) + 1
    words = [token.keyword for token in tokens]
    if words[0] == "COPY" and "STDIN" in words:
        raise SqlTextError(
            f"Line {line}: COPY ... FROM STDIN brings its own rows, which this tool can't load. "
            "Export the schema without data, for example with pg_dump --schema-only."
        )
    shifted = tuple(Token(t.kind, t.text, t.start - start, t.end - start) for t in tokens)
    return Statement(sql[start:end], line, shifted)


def _is_open(tokens: list[Token]) -> bool:
    """Tell whether a semicolon after these tokens belongs to the statement itself."""
    depth = 0
    body = 0
    creates_routine = (
        bool(tokens)
        and tokens[0].keyword == "CREATE"
        and bool({"FUNCTION", "PROCEDURE"} & {token.keyword for token in tokens[1:4]})
    )
    for token in tokens:
        if token.kind == "symbol" and token.text == "(":
            depth += 1
        elif token.kind == "symbol" and token.text == ")":
            depth -= 1
        elif creates_routine and depth == 0:
            if token.keyword == "BEGIN" or (token.keyword == "CASE" and body):
                body += 1
            elif token.keyword == "END" and body:
                body -= 1
    return depth > 0 or body > 0


def _tokens(sql: str) -> Iterator[Token]:
    position = 0
    line_has_token = False
    while position < len(sql):
        if sql[position] == "\\" and not line_has_token:
            # pg_dump writes psql commands such as \restrict, which the server doesn't know.
            position = _end_of_line(sql, position)
            continue
        match = _TOKEN.match(sql, position)
        if match is None:
            line = sql.count("\n", 0, position) + 1
            raise SqlTextError(f"Line {line}: a quote is opened here and never closed.")
        kind = str(match.lastgroup)
        if kind == "comment":
            position = _end_of_comment(sql, position)
            continue
        if kind == "space":
            line_has_token = line_has_token and "\n" not in match.group()
        else:
            line_has_token = True
            yield Token(kind, match.group(), match.start(), match.end())
        position = match.end()


def _end_of_line(sql: str, position: int) -> int:
    end = sql.find("\n", position)
    return len(sql) if end < 0 else end


def _end_of_comment(sql: str, position: int) -> int:
    """Find the end of a block comment. Postgres allows them to be nested."""
    depth = 0
    for edge in _COMMENT_EDGE.finditer(sql, position):
        depth += 1 if edge.group() == "/*" else -1
        if depth == 0:
            return edge.end()
    line = sql.count("\n", 0, position) + 1
    raise SqlTextError(f"Line {line}: a comment is opened here and never closed.")
