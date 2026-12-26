"""Knows a safer way for the usual traps.

Whether there is a problem is decided by what was observed, and whether the other way is
better is decided by running it through the same test. This module only writes it down.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from migration_locks.catalog import (
    Constraint,
    Index,
    Table,
    plain,
    read_constraints,
    read_indexes,
    read_tables,
)
from migration_locks.migration import Step
from migration_locks.sandbox import Connection
from migration_locks.sqltext import Token, read_name, split, split_at_commas

_BATCH_ROWS = 5000
_NOT_NULL_CAN_WAIT = 18  # the first version with NOT NULL ... NOT VALID
_CAN_REPACK = 19

_CLAUSES = {"CHECK", "CONSTRAINT", "DEFAULT", "GENERATED", "NOT", "NULL", "PRIMARY", "REFERENCES"}
_CLAUSES |= {"UNIQUE", "COLLATE"}
_SERIALS = {"SERIAL", "BIGSERIAL", "SMALLSERIAL", "SERIAL4", "SERIAL8", "SERIAL2"}

_TWICE = (
    "It reads the table twice and waits for open transactions. If it fails, it leaves an "
    "invalid index behind, which has to be dropped."
)
_CHECKED_LATER = (
    "New rows are checked at once. If an old row breaks the rule, the second statement fails "
    "and the constraint stays, marked as not valid."
)
_IN_BATCHES = (
    "Every batch is a transaction of its own. If it stops halfway, the rows so far stay "
    "changed, so it has to be safe to run again."
)


@dataclass(frozen=True)
class Way:
    title: str
    cost: str
    statements: tuple[str, ...] = ()  # empty if it can't be written down without a decision


@dataclass(frozen=True)
class Change:
    """The tables that a statement found, and what it has created."""

    tables: Mapping[int, Table]
    tables_after: Mapping[int, Table]
    constraints: tuple[Constraint, ...]
    indexes: tuple[Index, ...]


class Recorder:
    """Compares the catalog before and after each statement of a rehearsal.

    A safer way has to end with the same names, also where Postgres made them up.
    """

    def __init__(self, connection: Connection) -> None:
        self._connection = connection
        self._tables = read_tables(connection)
        self._constraints = read_constraints(connection)
        self._indexes = read_indexes(connection)
        self.changes: dict[int, Change] = {}

    def look(self, step: Step) -> None:
        tables = read_tables(self._connection)
        constraints = read_constraints(self._connection)
        indexes = read_indexes(self._connection)
        self.changes[step.number] = Change(
            tables=self._tables,
            tables_after=tables,
            constraints=tuple(c for oid, c in constraints.items() if oid not in self._constraints),
            indexes=tuple(i for oid, i in indexes.items() if oid not in self._indexes),
        )
        self._tables, self._constraints, self._indexes = tables, constraints, indexes


def find_way(step: Step, change: Change, version: int, has_rewritten: bool) -> Way | None:
    """Write a safer way for a statement that blocks for long, if one is known."""
    words = [token.keyword for token in step.statement.tokens]
    way: Way | None = None
    match words:
        case ["CREATE", *_]:
            way = _create_index(step, change)
        case ["ALTER", "TABLE", *_]:
            way = _AlterTable(step, change, version, has_rewritten).find_way()
        case ["REINDEX", *_] if "CONCURRENTLY" not in words:
            kinds = ("INDEX", "TABLE", "SCHEMA", "DATABASE")
            title = "Rebuild the index next to the old one"
            way = Way(title, _TWICE, (_insert_after(step, kinds, " CONCURRENTLY"),))
        case ["REFRESH", "MATERIALIZED", "VIEW", *_] if "CONCURRENTLY" not in words:
            way = _refresh(step, change)
        case ["UPDATE" | "DELETE", *_]:
            way = _change_in_batches(step, change)
        case ["VACUUM" | "CLUSTER", *_]:
            way = _repack(step, version)
    return way


def _create_index(step: Step, change: Change) -> Way | None:
    tokens = step.statement.tokens
    words = [token.keyword for token in tokens]
    if "INDEX" not in words[:3] or "CONCURRENTLY" in words[:4] or "ON" not in words:
        return None
    at = words.index("ON") + 1
    at += words[at] == "ONLY"
    name, after = read_name(tokens, at)
    table = _find_table(name, change.tables)
    title = "Build the index without blocking writes"
    if table is None or table.kind != "partitioned table":
        return Way(title, _TWICE, (_insert_after(step, ("INDEX",), " CONCURRENTLY"),))
    head = step.statement.cut(tokens[: words.index("INDEX") + 1])
    rest = step.statement.cut(tokens[after:])
    [top] = [index for index in change.indexes if index.table == table.oid]
    statements = _index_partitions(top, table, change, head, rest)
    cost = "The index of the whole table is valid as soon as every partition has its part. "
    return Way(title, cost + _TWICE, tuple(statements))


def _index_partitions(
    index: Index, table: Table, change: Change, head: str, rest: str
) -> list[str]:
    """Create an index on the partitioned table alone and attach one for every partition."""
    statements = [f"{head} {index.name} ON ONLY {table.label} {rest}"]
    for part in (other for other in change.indexes if other.parent == index.oid):
        partition = change.tables[part.table]
        if partition.kind == "partitioned table":
            statements += _index_partitions(part, partition, change, head, rest)
        else:
            statements.append(f"{head} CONCURRENTLY {part.name} ON {partition.label} {rest}")
        statements.append(f"ALTER INDEX {index.label} ATTACH PARTITION {part.label}")
    return statements


def _refresh(step: Step, change: Change) -> Way:
    name, _ = read_name(step.statement.tokens, 3)
    view = _find_table(name, change.tables)
    cost = (
        "It needs a unique index on the view and takes longer, because it compares the new "
        "rows with the old ones."
    )
    title = "Refresh the view next to the old content"
    if view is None or not view.unique:
        return Way(title, f"{cost} Create that index, then add CONCURRENTLY.")
    return Way(title, cost, (_insert_after(step, ("VIEW",), " CONCURRENTLY"),))


def _repack(step: Step, version: int) -> Way | None:
    tokens = step.statement.tokens
    words = [token.keyword for token in tokens]
    if words[0] == "VACUUM" and "FULL" not in words:
        return None
    title = "Rewrite the table next to the old one"
    if version < _CAN_REPACK:
        return Way(
            title,
            "Postgres 19 can do that with REPACK (CONCURRENTLY). For earlier versions there is "
            "the extension pg_repack.",
        )
    at = 1
    if tokens[at].text == "(":
        at = next(n for n, token in enumerate(tokens) if token.text == ")") + 1
    while words[at : at + 1] in (["ANALYZE"], ["FREEZE"], ["FULL"], ["VERBOSE"]):
        at += 1
    name, at = read_name(tokens, at)
    if not name:
        return Way(title, "Run REPACK (CONCURRENTLY) for one table after the other.")
    index = f" USING INDEX {read_name(tokens, at + 1)[0]}" if "USING" in words[at:] else ""
    cost = "It needs a primary key, takes longer, and locks the table only for a moment at the end."
    return Way(title, cost, (f"REPACK (CONCURRENTLY) {name}{index}",))


def _change_in_batches(step: Step, change: Change) -> Way | None:
    """Turn an UPDATE or a DELETE of a single table into a loop over its primary key."""
    tokens = step.statement.tokens
    words = [token.keyword for token in tokens]
    at = 1 + (words[1] == "FROM")
    at += words[at] == "ONLY"
    name, at = read_name(tokens, at)
    table = _find_table(name, change.tables)
    where = _find_word("WHERE", tokens)
    title = "Change the rows in batches"
    if table is None:
        return None
    if (
        len(table.primary_key) != 1
        or (words[0] == "UPDATE" and words[at] != "SET")
        or (words[0] == "DELETE" and at not in (where, len(tokens)))
        or any(_find_word(word, tokens[at:]) is not None for word in ("FROM", "USING", "RETURNING"))
    ):
        return Way(title, f"{_IN_BATCHES} Split it by a column with an index.")
    change_all = step.statement.cut(tokens[:where])
    condition = f" AND ({step.statement.cut(tokens[where + 1 :])})" if where else ""
    key = table.column(table.primary_key[0]).name
    return Way(title, _IN_BATCHES, (_loop(table.label, key, change_all, condition),))


def _loop(table: str, key: str, change: str, condition: str = "") -> str:
    return f"""DO $$
DECLARE
    first {table}.{key}%TYPE;
    last {table}.{key}%TYPE;
BEGIN
    SELECT {key} INTO first FROM {table} ORDER BY {key} LIMIT 1;
    WHILE FOUND LOOP
        SELECT {key} INTO last FROM (
            SELECT {key} FROM {table} WHERE {key} >= first ORDER BY {key} LIMIT {_BATCH_ROWS}
        ) AS batch ORDER BY {key} DESC LIMIT 1;
        {change} WHERE {key} BETWEEN first AND last{condition};
        COMMIT;
        SELECT {key} INTO first FROM {table} WHERE {key} > last ORDER BY {key} LIMIT 1;
    END LOOP;
END $$"""


class _AlterTable:
    """Takes ALTER TABLE apart, because each of its actions needs a way of its own."""

    def __init__(self, step: Step, change: Change, version: int, has_rewritten: bool) -> None:
        tokens = step.statement.tokens
        words = [token.keyword for token in tokens]
        at = 4 if words[2:4] == ["IF", "EXISTS"] else 2
        at += words[at] == "ONLY"
        self._name, at = read_name(tokens, at)
        self._actions = split_at_commas(tokens[at:])
        self._text = step.statement.cut
        self._version = version
        self._has_rewritten = has_rewritten
        self._change = change
        self._table = _find_table(self._name, change.tables)
        self._made = [c for c in change.constraints if self._table and c.table == self._table.oid]

    def find_way(self) -> Way | None:
        if self._table is None:
            return None
        ways: list[Way] = []
        statements: list[str] = []
        together: list[str] = []  # actions without a problem can stay in one statement
        for action in self._actions:
            way = self._safer_action(self._table, action)
            if way is None:
                together.append(self._text(action))
            elif not way.statements:
                return way
            else:
                ways.append(way)
                statements += [self._alter(", ".join(together))] if together else []
                statements += way.statements
                together = []
        if not ways:
            return None
        statements += [self._alter(", ".join(together))] if together else []
        return Way(ways[0].title, ways[0].cost, tuple(statements))

    def _safer_action(self, table: Table, action: Sequence[Token]) -> Way | None:
        words = [token.keyword for token in action]
        match words:
            case ["ADD", "CONSTRAINT" | "CHECK" | "FOREIGN" | "UNIQUE" | "PRIMARY", *_]:
                name, rule = _split_name(action[1:])
                return self._add_constraint(table, name, self._text(rule))
            case ["ADD", *_] if "EXCLUDE" not in words[:2]:
                return self._add_column(table, action)
            case ["ALTER", *_, "SET", "NOT", "NULL"]:
                return self._set_not_null(read_name(action, 1 + (words[1] == "COLUMN"))[0])
            case ["ALTER", *_] if "TYPE" in words[2:6]:
                return Way(
                    "Add a new column instead of converting the old one",
                    "There is no way to do this in place. Add a column with the new type, let a "
                    "trigger fill it for new rows, copy the old rows in batches, and swap the "
                    "names of the two columns in a short transaction.",
                )
            case ["ATTACH", "PARTITION", *_]:
                return self._attach(action)
        return None

    def _add_constraint(self, table: Table, name: str, text: str) -> Way | None:
        """Write a safer way for a constraint, given the way it would be added to a table."""
        [rule] = split(text)
        words = [token.keyword for token in rule.tokens]
        if words[-2:] == ["NOT", "VALID"] or "USING" in words:
            return None
        kind = {"CHECK": "c", "FOREIGN": "f", "UNIQUE": "u", "PRIMARY": "p"}[words[0]]
        name = name or self._made_up_name(kind)
        if kind in "cf":
            return Way(
                "Add the constraint now and check the old rows afterwards",
                _CHECKED_LATER,
                (
                    self._alter(f"ADD CONSTRAINT {name} {text} NOT VALID"),
                    self._alter(f"VALIDATE CONSTRAINT {name}"),
                ),
            )
        opening = next(n for n, token in enumerate(rule.tokens) if token.text == "(")
        columns = rule.cut(rule.tokens[opening:])
        options = rule.cut(rule.tokens[1:opening]) if kind == "u" else ""  # NULLS NOT DISTINCT
        statements: list[str] = []
        if kind == "p":
            keys = {plain(part[0].text) for part in split_at_commas(rule.tokens[opening + 1 : -1])}
            nullable = [c.name for c in table.columns if plain(c.name) in keys and not c.not_null]
            statements = [s for column in nullable for s in self._set_not_null(column).statements]
        return Way(
            "Build the unique index first and turn it into the constraint",
            _TWICE,
            (
                *statements,
                f"CREATE UNIQUE INDEX CONCURRENTLY {name} ON {self._name} "
                f"{columns} {options}".rstrip(),
                self._alter(
                    f"ADD CONSTRAINT {name} {'UNIQUE' if kind == 'u' else 'PRIMARY KEY'} "
                    f"USING INDEX {name}"
                ),
            ),
        )

    def _made_up_name(self, kind: str) -> str:
        """Return the name that Postgres gave to the next constraint without one."""
        found = next(constraint for constraint in self._made if constraint.kind == kind)
        self._made.remove(found)
        return found.name

    def _set_not_null(self, column: str) -> Way:
        assert self._table is not None
        after = self._change.tables_after[self._table.oid]
        number = next(c.number for c in after.columns if plain(c.name) == plain(column))
        made = [c.name for c in self._made if c.kind == "n" and c.columns == (number,)]
        if self._version >= _NOT_NULL_CAN_WAIT and made:
            return Way(
                "Add the rule now and check the old rows afterwards",
                _CHECKED_LATER,
                (
                    self._alter(f"ADD CONSTRAINT {made[0]} NOT NULL {column} NOT VALID"),
                    self._alter(f"VALIDATE CONSTRAINT {made[0]}"),
                ),
            )
        name = f"{plain(self._table.label).split('.')[-1]}_{plain(column)}_not_null"
        return Way(
            "Prove it with a check constraint first",
            "A valid check constraint is proof enough for Postgres, so SET NOT NULL doesn't "
            "read the table again. If an old row is NULL, the second statement fails.",
            (
                self._alter(f"ADD CONSTRAINT {name} CHECK ({column} IS NOT NULL) NOT VALID"),
                self._alter(f"VALIDATE CONSTRAINT {name}"),
                self._alter(f"ALTER COLUMN {column} SET NOT NULL"),
                self._alter(f"DROP CONSTRAINT {name}"),
            ),
        )

    def _add_column(self, table: Table, action: Sequence[Token]) -> Way | None:
        """Add the bare column first, and afterwards what reads or writes all rows."""
        words = [token.keyword for token in action]
        at = 1 + (words[1] == "COLUMN")
        at += 3 * (words[at : at + 3] == ["IF", "NOT", "EXISTS"])
        column, at = read_name(action, at)
        kind, *clauses = _split_clauses(action[at:])
        if "GENERATED" in words or {token.keyword for token in kind} & _SERIALS:
            return Way(
                "Add a plain column and fill it in batches",
                "Postgres writes the whole table anew to fill this column. A plain column that a "
                "trigger fills for new rows, and a loop for the old ones, avoid that.",
            )
        is_filled = self._has_rewritten and any(c[0].keyword == "DEFAULT" for c in clauses)
        bare = [self._text(action[:at]), self._text(kind)]
        fill, rules, not_null = list[Way](), list[Way](), list[Way]()
        for clause in clauses:
            name, rule = _split_name(clause)
            text, word = self._text(rule), rule[0].keyword
            inline = {"REFERENCES": f"FOREIGN KEY ({column}) {text}", "CHECK": text}
            inline["UNIQUE"] = f"UNIQUE ({column})"
            if word in inline:
                way = self._add_constraint(table, name, inline[word])
                rules += [way] if way else []
            elif word == "DEFAULT" and is_filled:
                fill.append(self._fill_column(table, column, text))
            elif word == "NOT" and is_filled:
                not_null.append(self._set_not_null(column))
            else:
                bare.append(self._text(clause))
        ways = [*fill, *not_null, *rules]
        if not ways or any(not way.statements for way in ways):
            return ways[0] if ways else None
        add = self._alter(" ".join(bare))
        return Way(ways[0].title, ways[0].cost, (add, *(s for way in ways for s in way.statements)))

    def _fill_column(self, table: Table, column: str, default: str) -> Way:
        title = "Add an empty column and fill it in batches"
        if len(table.primary_key) != 1:
            return Way(title, f"{_IN_BATCHES} Split it by a column with an index.")
        key = table.column(table.primary_key[0]).name
        change = f"UPDATE {table.label} SET {column} = DEFAULT"
        return Way(
            title,
            _IN_BATCHES,
            (
                self._alter(f"ALTER COLUMN {column} SET {default}"),
                _loop(table.label, key, change, f" AND {column} IS NULL"),
            ),
        )

    def _attach(self, action: Sequence[Token]) -> Way | None:
        """Prove with a check constraint that the rows belong into the partition."""
        name, _ = read_name(action, 2)
        table = _find_table(name, self._change.tables_after)
        if table is None or not table.bounds or "satisfies_hash_partition" in table.bounds:
            return None
        rule = f"{plain(table.label).split('.')[-1]}_bounds"
        return Way(
            "Prove with a check constraint that the rows fit",
            "A valid check constraint with the bounds of the partition is proof enough for "
            "Postgres, so ATTACH PARTITION doesn't read the rows.",
            (
                f"ALTER TABLE {name} ADD CONSTRAINT {rule} CHECK {table.bounds} NOT VALID",
                f"ALTER TABLE {name} VALIDATE CONSTRAINT {rule}",
                self._alter(self._text(action)),
                f"ALTER TABLE {name} DROP CONSTRAINT {rule}",
            ),
        )

    def _alter(self, action: str) -> str:
        return f"ALTER TABLE {self._name} {action}"


def _find_table(name: str, tables: Mapping[int, Table]) -> Table | None:
    return next((t for t in tables.values() if plain(t.label) == plain(name)), None)


def _insert_after(step: Step, words: Sequence[str], text: str) -> str:
    """Add text behind the first of these words."""
    end = next(token.end for token in step.statement.tokens if token.keyword in words)
    return step.statement.text[:end] + text + step.statement.text[end:]


def _find_word(word: str, tokens: Sequence[Token]) -> int | None:
    """Find a word that isn't inside parentheses."""
    depth = 0
    for position, token in enumerate(tokens):
        depth += (token.text == "(") - (token.text == ")")
        if token.keyword == word and depth == 0:
            return position
    return None


def _split_name(tokens: Sequence[Token]) -> tuple[str, Sequence[Token]]:
    """Separate CONSTRAINT and its name from the rule that follows."""
    if tokens[0].keyword == "CONSTRAINT":
        return tokens[1].text, tokens[2:]
    return "", tokens


def _split_clauses(tokens: Sequence[Token]) -> list[list[Token]]:
    """Split the definition of a column into its type and its clauses, such as NOT NULL."""
    words = [token.keyword for token in tokens]
    parts: list[list[Token]] = [[]]
    depth = 0
    for position, token in enumerate(tokens):
        depth += (token.text == "(") - (token.text == ")")
        before = words[max(position - 2, 0) : position]
        starts = token.keyword in _CLAUSES and depth == 0
        # ON DELETE SET NULL, NOT DEFERRABLE, and the rule after CONSTRAINT and its name
        goes_on = before[-1:] in (["SET"], ["NOT"]) or before[:1] == ["CONSTRAINT"]
        if starts and not goes_on and words[position + 1 : position + 2] != ["DEFERRABLE"]:
            parts.append([])
        parts[-1].append(token)
    return parts
