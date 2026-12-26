"""Reads how many rows a session has read and written. Postgres counts them exactly."""

from migration_locks.sandbox import Connection


def start_counting(connection: Connection) -> None:
    """Hand in the counts of finished transactions, so that the next one begins at zero."""
    connection.execute("SELECT pg_stat_force_next_flush()")


def touched_rows(connection: Connection, is_finished: bool) -> dict[int, int]:
    """Return the rows read or written by table, in this transaction or in all finished ones."""
    if is_finished:
        connection.execute("SELECT pg_stat_force_next_flush()")
    rows = connection.execute(
        f"""
        SELECT relid, coalesce(seq_tup_read, 0) + coalesce(idx_tup_fetch, 0)
                      + n_tup_ins + n_tup_upd + n_tup_del
        FROM {"pg_stat_user_tables" if is_finished else "pg_stat_xact_user_tables"}
        """
    )
    return dict(rows.fetchall())


def changed_tables(connection: Connection) -> frozenset[int]:
    """Return the tables with rows that this transaction has updated or deleted."""
    rows = connection.execute(
        "SELECT relid FROM pg_stat_xact_user_tables WHERE n_tup_upd + n_tup_del > 0"
    )
    return frozenset(relid for (relid,) in rows)
