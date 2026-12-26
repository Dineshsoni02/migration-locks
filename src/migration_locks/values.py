"""Writes SQL expressions that produce values of a given type.

An expression may use random() and gen.i, the number of the row. When a column has
conditions, there are several expressions to choose from, built from what the conditions
mention. The caller lets Postgres decide which of them meet the conditions.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import IntEnum
from itertools import pairwise

from psycopg import sql as quoting

from migration_locks.catalog import DataType
from migration_locks.sqltext import split

_NEWEST = "2026-01-01"
_ORDINARY_RANGE = 1000
_LONGEST_TEXT = 10_000
_SHORT_TEXT = 16
_MOST_LITERALS = 12

_LARGEST = {"int2": 32_767, "int4": 2_147_483_647, "int8": 10**15, "oid": 2_147_483_647}
_NUMBERS = {*_LARGEST, "numeric", "float4", "float8", "money"}
_TEXTS = {"text", "varchar", "bpchar", "citext", "name"}
_MOMENTS = {"date", "timestamp", "timestamptz"}

_NUMBER = re.compile(r"-?\d+(\.\d+)?")
_MOMENT = re.compile(r"\d{4}-\d\d-\d\d.*")
_REPEATED = re.compile(r"\{(\d+)")  # the 2 in a pattern such as [A-Z]{2}
_PREFIX = re.compile(r"\^?([\w-]{2,})[%\[\\(]")  # the ORD- in 'ORD-%' or '^ORD-[0-9]+$'

_SIMPLE = {
    "bool": "random() < 0.5",
    "uuid": "md5(random()::text || gen.i)::uuid",
    "json": "json_build_object('id', gen.i, 'note', md5(gen.i::text))",
    "jsonb": "jsonb_build_object('id', gen.i, 'note', md5(gen.i::text))",
    "bytea": "decode(md5(gen.i::text), 'hex')",
    "time": "time '00:00' + random() * interval '24 hours'",
    "timetz": "timetz '00:00+00' + random() * interval '24 hours'",
    "interval": "gen.i * interval '1 second'",
    "inet": "inet '10.0.0.0' + gen.i",
    "cidr": "(inet '10.0.0.0' + gen.i)::cidr",
    "macaddr": "('08002b' || lpad(to_hex(gen.i % 16777216), 6, '0'))::macaddr",
    "tsvector": "to_tsvector('simple', md5(gen.i::text))",
    "xml": "xmlelement(name item, gen.i)",
    "hstore": "('id=>' || gen.i)::hstore",
    "ltree": "('top.item' || gen.i)::ltree",
    "point": "point(random() * 100, random() * 100)",
}

# How far the end of a range lies behind its start. Neighbours touch but never overlap.
_RANGE_STEP = {"timestamp": "interval '1 minute'", "timestamptz": "interval '1 minute'"}

_SHAPES = (
    "'user' || gen.i || '@example.com'",
    "'https://example.com/' || gen.i",
    "'item-' || gen.i",
    "gen.i::text",
    "translate(gen.i::text, '0123456789', 'abcdefghij')",
    "translate(gen.i::text, '0123456789', 'ABCDEFGHIJ')",
    "'AB' || lpad(gen.i::text, 6, '0')",
    "'+1' || lpad((gen.i % 10000000000)::text, 10, '0')",
    "'#' || lpad(to_hex(gen.i % 16777216), 6, '0')",
    "md5(gen.i::text)::uuid::text",
)


class Spread(IntEnum):
    """How different the values of an expression are from row to row."""

    CONSTANT = 0
    RANDOM = 1
    DISTINCT = 2


@dataclass(frozen=True)
class Expression:
    sql: str
    spread: Spread = Spread.DISTINCT


@dataclass(frozen=True)
class Literals:
    """The constants in a piece of SQL. Valid values are often equal or close to them."""

    texts: tuple[str, ...] = ()
    numbers: tuple[str, ...] = ()
    moments: tuple[str, ...] = ()

    @staticmethod
    def find(conditions: Iterable[str]) -> "Literals":
        found: list[str] = []
        for condition in conditions:
            for token in (t for statement in split(condition) for t in statement.tokens):
                if token.kind == "string" and token.text.startswith("'"):
                    found.append(token.text[1:-1].replace("''", "'"))
                elif token.kind == "number":
                    found.append(token.text)
        texts = tuple(dict.fromkeys(found))[:_MOST_LITERALS]
        return Literals(
            texts=texts,
            numbers=tuple(text for text in texts if _NUMBER.fullmatch(text)),
            moments=tuple(text for text in texts if _MOMENT.fullmatch(text)),
        )


def expressions(kind: DataType, distinct: bool, near: Literals) -> list[Expression]:
    """Return ways to write a value, the most ordinary one first. Empty for unknown types."""
    if kind.labels:
        labels = ", ".join(quote(label) for label in kind.labels)
        pick = f"(ARRAY[{labels}])[1 + floor(random() * {len(kind.labels)})::int]"
        return [Expression(pick, Spread.CONSTANT)]
    if kind.name in ("bit", "varbit"):
        return [Expression(f"gen.i::bit({kind.length or 64})")]
    if kind.name in _SIMPLE:
        return [Expression(_SIMPLE[kind.name])]
    for names, write in ((_NUMBERS, _numbers), (_TEXTS, _texts), (_MOMENTS, _moments)):
        if kind.name in names:
            return write(kind, distinct, near)
    return _nested(kind)


def mentioned(kind: DataType, texts: Iterable[str]) -> list[Expression]:
    """Use constants from elsewhere, such as a default, where the type can hold them."""
    if kind.name in _TEXTS:
        return [Expression(quote(text), Spread.CONSTANT) for text in texts]
    if kind.name in _NUMBERS:
        return [Expression(text, Spread.CONSTANT) for text in texts if _NUMBER.fullmatch(text)]
    return []


def narrower(one: DataType, other: DataType) -> DataType:
    """Return the type whose values also fit the other one, for a column that changes."""
    if one.name in _TEXTS and other.name in _TEXTS:
        return min(one, other, key=_longest)
    if one.name in _NUMBERS and other.name in _NUMBERS:
        return min(one, other, key=_largest)
    return other if one.name in _TEXTS else one


def quote(text: str) -> str:
    return quoting.Literal(text).as_string()


def _nested(kind: DataType) -> list[Expression]:
    """Build arrays and ranges from values of the type inside them."""
    is_array = kind.name.startswith("_")
    inner = expressions(kind.element, not is_array, Literals()) if kind.element else []
    if not inner or kind.element is None:
        return []
    value = f"({inner[0].sql})::{kind.element.sql}"
    if is_array:
        return [Expression(f"ARRAY[{value}, {value}]")]
    step = _RANGE_STEP.get(kind.element.name, "1")
    return [Expression(f"{kind.name}({value}, {value} + {step})")]


def _largest(kind: DataType) -> int:
    if kind.precision is not None:
        return int("9" * (kind.precision - kind.scale) or 0)
    return _LARGEST.get(kind.name, 10**6)


def _longest(kind: DataType) -> int:
    return min(kind.length or _LONGEST_TEXT, 63 if kind.name == "name" else _LONGEST_TEXT)


def _numbers(kind: DataType, distinct: bool, near: Literals) -> list[Expression]:
    largest = _largest(kind)
    spread = min(_ORDINARY_RANGE, largest) or 0.9
    if kind.name in _LARGEST:
        fit = "floor({})::bigint"
    elif kind.name in ("numeric", "money"):
        fit = f"round(({{}})::numeric, {2 if kind.precision is None else kind.scale})"
    else:
        fit = "({})"

    if distinct and largest:
        found = [Expression(f"(gen.i - 1) % {largest} + 1")]
    else:
        found = [Expression(fit.format(f"random() * {spread}"), Spread.RANDOM)]
    if not near.numbers:
        return found

    close = [
        Expression(f"{number}{change}", Spread.CONSTANT)
        for change in ("", " + 1", " - 1")
        for number in near.numbers
    ]
    low, high = min(near.numbers, key=float), max(near.numbers, key=float)
    for start, end in ((low, high), (high, f"{high} + {spread}"), (f"{low} - {spread}", low)):
        between = f"{start} + random() * (({end}) - ({start}))"
        close.append(Expression(fit.format(between), Spread.RANDOM))
    # A value outside of the type would end the whole query, so it is cut off at the limits.
    smallest = 0 if kind.name == "oid" else -largest
    limit = f"least(greatest({{}}, {smallest}), {largest})"
    return found + [Expression(limit.format(e.sql), e.spread) for e in close]


def _texts(kind: DataType, distinct: bool, near: Literals) -> list[Expression]:
    limit = _longest(kind)
    if not distinct:
        ordinary = "md5(random()::text)"
    elif limit < _SHORT_TEXT:
        ordinary = f"lpad(to_hex(gen.i), {limit}, '0')"
    else:
        ordinary = "to_hex(gen.i) || '-' || md5(gen.i::text)"

    found = [Expression(ordinary)]
    if near.texts:
        found += [Expression(quote(text), Spread.CONSTANT) for text in near.texts]
        found += [Expression(shape) for shape in _SHAPES]
    lengths = [number for number in near.numbers if number.isdigit()]
    for text in near.texts:
        lengths += _REPEATED.findall(text)
        if prefix := _PREFIX.match(text):
            found.append(Expression(f"{quote(prefix.group(1))} || gen.i"))
    for length in dict.fromkeys(lengths):
        if 0 < int(length) <= _LONGEST_TEXT:
            for letters in ("abcdefghij", "ABCDEFGHIJ", "0123456789"):
                word = f"translate(gen.i::text, '0123456789', '{letters}')"
                found.append(Expression(f"lpad({word}, {length}, '{letters[0]}')"))
    return [Expression(f"left({e.sql}, {limit})", e.spread) for e in found]


def _moments(kind: DataType, distinct: bool, near: Literals) -> list[Expression]:
    if not distinct:
        past = f"{kind.name} '{_NEWEST}' - random() * interval '730 days'"
    elif kind.name == "date":
        past = f"date '{_NEWEST}' - (gen.i % 1000000)::int"
    else:
        past = f"{kind.name} '{_NEWEST}' - gen.i * interval '1 minute'"

    found = [Expression(past)]
    moments = [f"timestamptz {quote(text)}" for text in near.moments]
    for start, end in pairwise(moments):
        found.append(Expression(f"{start} + random() * ({end} - {start})", Spread.RANDOM))
    for moment in moments:
        found.append(Expression(moment, Spread.CONSTANT))
        for sign in "+-":
            nearby = f"{moment} {sign} random() * interval '30 days'"
            found.append(Expression(nearby, Spread.RANDOM))
    return found
