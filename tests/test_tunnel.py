import subprocess
import sys
import time

import psycopg
import pytest

from migration_locks.tunnel import Tunnel


def test_a_client_notices_at_once_that_the_other_side_has_hung_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While Postgres still starts, the program in the container ends at once."""

    def start(*arguments: str) -> "subprocess.Popen[bytes]":
        pipe = subprocess.PIPE
        return subprocess.Popen([sys.executable, "-c", ""], bufsize=0, stdin=pipe, stdout=pipe)

    monkeypatch.setattr("migration_locks.docker.start", start)
    tunnel = Tunnel("any-container")
    began = time.monotonic()
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(host=tunnel.directory.as_posix(), user="postgres", connect_timeout=20)
    tunnel.close()

    assert time.monotonic() - began < 10
