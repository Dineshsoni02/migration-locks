"""Loads a pasted schema, such as the output of pg_dump --schema-only."""

import re
from collections.abc import Sequence

import psycopg
from psycopg.errors import FeatureNotSupported, UndefinedFile, UndefinedObject

from migration_locks.errors import InputError
from migration_locks.sandbox import Connection
from migration_locks.sqltext import Statement

_MISSING_ROLE = re.compile(r'role "(?P<name>.+)" does not exist')
_MOST_ROLES = 100


class SchemaError(InputError):
    """The schema can't be loaded as it is."""


def load_schema(connection: Connection, statements: Sequence[Statement]) -> None:
    """Run the statements of a schema, and create the roles that they mention."""
    for _ in range(_MOST_ROLES):
        try:
            # All in one go is much faster, but doesn't tell which statement has failed.
            connection.execute(";\n".join(statement.text for statement in statements))
        except UndefinedObject as error:
            role = _MISSING_ROLE.search(error.diag.message_primary or "")
            if role is None:
                break
            name = role["name"].replace('"', '""')
            connection.execute(f'CREATE ROLE "{name}"')
        except psycopg.Error:
            break
        else:
            return
    for statement in statements:
        try:
            connection.execute(statement.text)
        except psycopg.Error as error:
            raise SchemaError(_explain(statement, error)) from error


def _explain(statement: Statement, error: psycopg.Error) -> str:
    text = f"The schema can't be loaded. Line {statement.line}: {error.diag.message_primary}"
    if isinstance(error, UndefinedFile | FeatureNotSupported) and "extension" in text:
        return (
            f"{text}. The official Postgres image only has the extensions that come with "
            "Postgres. Remove what depends on this one from the schema."
        )
    return text
