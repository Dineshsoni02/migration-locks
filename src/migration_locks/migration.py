"""Runs the statements of a migration one by one, the way a migration tool does."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

import psycopg
from psycopg.errors import ActiveSqlTransaction, InvalidTransactionTermination
from psycopg.pq import TransactionStatus

from migration_locks.observer import NOW
from migration_locks.sandbox import Connection
from migration_locks.sqltext import Statement

STATEMENT_SECONDS = 60
LIMITS = {"statement_timeout": str(STATEMENT_SECONDS * 1000)}

_SETTINGS = {"SET", "RESET", "SHOW"}


@dataclass(frozen=True)
class Step:
    number: int
    statement: Statement
    runs_alone: bool = False  # Postgres refuses it inside a transaction

    @property
    def is_setting(self) -> bool:
        """Tell whether it only changes the session or the transaction, not the database."""
        return self.statement.controls_transaction or self.statement.tokens[0].keyword in _SETTINGS


@dataclass(frozen=True)
class Migration:
    steps: tuple[Step, ...]
    in_one_transaction: bool = False


@dataclass(frozen=True)
class Failure:
    number: int  # of the statement
    sqlstate: str
    message: str
    detail: str
    table: str
    column: str
    kept_until: int  # the statements up to this number stay applied, 0 means none
    invalid_indexes: tuple[str, ...]  # that exist now, but can't be used


class MigrationSession:
    """Decides when a transaction begins and ends.

    Each statement gets a transaction of its own, unless the script contains BEGIN and
    COMMIT or the whole script is meant to run in one transaction.
    """

    def __init__(self, connection: Connection, in_one_transaction: bool) -> None:
        self.connection = connection
        self._in_one_transaction = in_one_transaction
        self._for_one_statement = False
        self._began = False

    @property
    def is_open(self) -> bool:
        """Tell whether locks of earlier statements are still held."""
        return self.connection.info.transaction_status != TransactionStatus.IDLE

    def run(self, step: Step) -> tuple[float, float]:
        """Run a statement and return when it began and ended, on the clock of the server.

        A transaction that was opened for this statement stays open until settle() is
        called, because its locks are only visible until then.
        """
        if self._in_one_transaction and not self._began:
            self.connection.execute("BEGIN")
            self._began = True
        needs_own = not (self.is_open or step.runs_alone or step.is_setting)
        if needs_own:
            self.connection.execute("BEGIN")
        self._for_one_statement = needs_own
        is_alone = not self.is_open
        # Sent in one go, so that the way into the container isn't part of the time.
        with self.connection.pipeline() as pipeline:
            began = self.connection.execute(f"SELECT {NOW}")
            if is_alone:
                pipeline.sync()
            self.connection.execute(step.statement.text)
            if is_alone:
                pipeline.sync()
            ended = self.connection.execute(f"SELECT {NOW}")
        return _number(began), _number(ended)

    def settle(self) -> None:
        """End the transaction that was opened for the last statement alone."""
        if self._for_one_statement:
            self.connection.execute("COMMIT")
            self._for_one_statement = False

    def undo(self) -> None:
        if self.is_open:
            self.connection.execute("ROLLBACK")
        self._for_one_statement = False

    def finish(self) -> None:
        if self.is_open:
            self.connection.execute("COMMIT")


def rehearse(
    connection: Connection,
    statements: Sequence[Statement],
    in_one_transaction: bool,
    after_each: Callable[[Step], None] = lambda step: None,
) -> tuple[Migration, Failure | None]:
    """Run a migration to find out what fails and which statements have to run alone.

    If one fails, the migration that is returned ends with it.
    """
    session = MigrationSession(connection, in_one_transaction)
    steps: list[Step] = []
    kept_until = 0
    for number, statement in enumerate(statements, start=1):
        step = Step(number, statement)
        try:
            try:
                session.run(step)
            except (ActiveSqlTransaction, InvalidTransactionTermination):
                if not session._for_one_statement:
                    raise
                session.undo()
                step = replace(step, runs_alone=True)
                session.run(step)
            steps.append(step)
            after_each(step)
            session.settle()
            if not session.is_open:
                kept_until = number
        except psycopg.Error as error:
            session.undo()
            if step not in steps:
                steps.append(step)
            failure = _failure(connection, number, error, kept_until)
            return Migration(tuple(steps), in_one_transaction), failure
    try:
        session.finish()
    except psycopg.Error as error:  # such as a deferred constraint
        failure = _failure(connection, len(steps), error, kept_until)
        return Migration(tuple(steps), in_one_transaction), failure
    return Migration(tuple(steps), in_one_transaction), None


def _failure(connection: Connection, number: int, error: psycopg.Error, kept_until: int) -> Failure:
    invalid = connection.execute(
        "SELECT indexrelid::regclass::text FROM pg_index WHERE NOT indisvalid ORDER BY 1"
    )
    return Failure(
        number=number,
        sqlstate=error.sqlstate or "",
        message=error.diag.message_primary or str(error).strip(),
        detail=error.diag.message_detail or error.diag.message_hint or "",
        table=error.diag.table_name or "",
        column=error.diag.column_name or "",
        kept_until=kept_until,
        invalid_indexes=tuple(name for (name,) in invalid),
    )


def _number(cursor: psycopg.Cursor[tuple[object, ...]]) -> float:
    row = cursor.fetchone()
    assert row is not None
    return float(str(row[0]))
