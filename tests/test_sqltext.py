import pytest

from migration_locks.sqltext import SqlTextError, conjuncts, created_tables, split


def texts(sql: str) -> list[str]:
    return [statement.text for statement in split(sql)]


def test_splits_at_semicolons_and_remembers_lines() -> None:
    statements = split("-- first\nALTER TABLE a ADD b int;\n\n\nDROP TABLE c")

    assert [(s.text, s.line) for s in statements] == [
        ("ALTER TABLE a ADD b int", 2),
        ("DROP TABLE c", 5),
    ]


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO t VALUES ('a;b', 'it''s;')",
        r"INSERT INTO t VALUES (E'it\'s; fine')",
        'ALTER TABLE "odd;name" ADD "a""b;" int',
        "SELECT 1 /* a; /* nested; */ b; */ + 2",
        "SELECT 1 -- not; here\n + 2",
        "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS $$ SELECT 1; $$",
        "DO $body$ BEGIN PERFORM $$;$$; END $body$",
        "CREATE RULE r AS ON INSERT TO t DO ALSO (SELECT 1; SELECT 2)",
        "CREATE FUNCTION f(a int) RETURNS int BEGIN ATOMIC "
        "SELECT CASE WHEN a > 0 THEN 1 END; SELECT 2; END",
    ],
)
def test_keeps_semicolons_that_belong_to_the_statement(sql: str) -> None:
    assert texts(f"{sql}; SELECT 'next'") == [sql, "SELECT 'next'"]


def test_begin_outside_a_function_body_is_an_ordinary_statement() -> None:
    assert texts("BEGIN; DROP TABLE a; END;") == ["BEGIN", "DROP TABLE a", "END"]


def test_empty_statements_and_comments_disappear() -> None:
    assert texts(";;\n-- nothing\n/* here */;") == []


def test_skips_the_psql_commands_that_pg_dump_writes() -> None:
    dump = "\\restrict abc\n\nCREATE TABLE a (b int);\n\\unrestrict abc\n"

    assert texts(dump) == ["CREATE TABLE a (b int)"]


@pytest.mark.parametrize(
    ("sql", "line"),
    [("SELECT 1;\nSELECT 'open", 2), ("SELECT 1;\n\n/* open", 3), ("DO $$ BEGIN", 1)],
)
def test_names_the_line_of_an_unclosed_quote_or_comment(sql: str, line: int) -> None:
    with pytest.raises(SqlTextError, match=f"Line {line}: .* never closed"):
        split(sql)


def test_refuses_rows_from_a_dump_with_data() -> None:
    with pytest.raises(SqlTextError, match="schema-only"):
        split("CREATE TABLE a (b int);\nCOPY a (b) FROM stdin;\n1\n\\.\n")


def test_finds_the_tables_a_schema_creates() -> None:
    schema = """
        CREATE TABLE users (id int);
        create unlogged table if not exists app."Orders" (id int);
        CREATE TABLE events (at date) PARTITION BY RANGE (at);
        CREATE TABLE events_2026 PARTITION OF events DEFAULT;
        CREATE TEMP TABLE scratch (id int);
        CREATE INDEX ON users (id);
        -- CREATE TABLE commented (id int);
    """

    assert created_tables(schema) == ["users", 'app."Orders"', "events"]


@pytest.mark.parametrize(
    ("condition", "parts"),
    [
        ("((a > 0) AND (b > 0))", ["a > 0", "b > 0"]),
        ("((a > 0) AND ((b > 0) AND (c = ')')))", ["a > 0", "b > 0", "c = ')'"]),
        ("((a > 0) OR (b > 0))", ["((a > 0) OR (b > 0))"]),
        ("(NOT ((a > 0) AND (b > 0)))", ["(NOT ((a > 0) AND (b > 0)))"]),
        ("(a) = (b)", ["(a) = (b)"]),
    ],
)
def test_splits_a_condition_at_its_outer_ands(condition: str, parts: list[str]) -> None:
    assert [part.text.strip("()") for part in conjuncts(condition)] == [
        p.strip("()") for p in parts
    ]
