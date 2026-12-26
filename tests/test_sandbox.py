import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator

import psycopg
import pytest

from migration_locks.docker import run
from migration_locks.sandbox import Sandbox, SandboxError

pytestmark = pytest.mark.docker

if sys.platform == "win32":
    OWN_GROUP, CTRL_C = subprocess.CREATE_NEW_PROCESS_GROUP, signal.CTRL_BREAK_EVENT
else:
    OWN_GROUP, CTRL_C = 0, signal.SIGINT

HOLD_OPEN = """
import sys, time
from migration_locks.sandbox import Sandbox
with Sandbox(15) as box:
    print(box.name, flush=True)
    time.sleep(120)
"""


def docker(*arguments: str) -> str:
    result = subprocess.run(["docker", *arguments], capture_output=True, text=True, check=False)
    return result.stdout + result.stderr


def exists(container: str) -> bool:
    return container in docker("ps", "--all", "--format", "{{.Names}}")


def wait_until_gone(container: str) -> bool:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if not exists(container):
            return True
        time.sleep(0.2)
    return False


def test_has_no_network_and_a_memory_limit(sandbox: Sandbox) -> None:
    addresses = docker("exec", sandbox.name, "ip", "-oneline", "address")
    outside = docker("exec", sandbox.name, "wget", "-T", "3", "-O-", "http://1.1.1.1")
    limits = docker("inspect", sandbox.name, "--format", "{{.HostConfig.Memory}} {{.Mounts}}")

    assert {line.split()[1] for line in addresses.splitlines()} == {"lo"}
    assert "Network unreachable" in outside
    assert docker("port", sandbox.name) == ""
    assert limits.split()[0] == str(1024**3)


def test_every_copy_starts_from_the_same_state(sandbox: Sandbox) -> None:
    sandbox.create("original")
    with sandbox.connect("original") as connection:
        connection.execute("CREATE TABLE a AS SELECT 1 AS b")

    with sandbox.copy("original") as first, sandbox.connect(first) as connection:
        connection.execute("DROP TABLE a")
    with sandbox.copy("original") as second, sandbox.connect(second) as connection:
        assert connection.execute("SELECT b FROM a").fetchall() == [(1,)]

    with pytest.raises(psycopg.OperationalError, match="does not exist"):
        sandbox.connect(first)


def test_the_container_is_removed_after_an_error() -> None:
    name = ""
    with pytest.raises(ZeroDivisionError), Sandbox(15) as box:
        name = box.name
        assert exists(name)
        _ = 1 / 0

    assert not exists(name)


def test_stopping_from_another_thread_ends_the_connections() -> None:
    with Sandbox(15) as box, box.connect() as connection:
        box.close()

        with pytest.raises(psycopg.OperationalError):
            connection.execute("SELECT 1")
        with pytest.raises(SandboxError, match="not running"):
            box.connect()


def test_the_container_is_gone_when_closing_returns_even_if_another_thread_closes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    is_removing = threading.Event()

    def remove_slowly(*arguments: str) -> tuple[bool, str]:
        is_removing.set()
        time.sleep(1)
        return run(*arguments)

    with Sandbox(15) as box:
        monkeypatch.setattr("migration_locks.docker.run", remove_slowly)
        threading.Thread(target=box.close).start()
        is_removing.wait()
        box.close()
        assert not exists(box.name)


@pytest.fixture
def short_folder() -> Iterator[str]:
    """For what a killed program leaves behind. The usual tmp_path is too long for a socket."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        yield folder


@pytest.mark.parametrize("how", ["kill", "interrupt"])
def test_the_container_disappears_with_the_program(how: str, short_folder: str) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", HOLD_OPEN],
        stdout=subprocess.PIPE,
        text=True,
        creationflags=OWN_GROUP,
        env={**os.environ, "TMPDIR": short_folder},
    )
    assert process.stdout is not None
    container = process.stdout.readline().strip()
    assert exists(container)

    if how == "kill":
        process.kill()
    else:
        process.send_signal(CTRL_C)

    assert wait_until_gone(container)
    process.wait(20)
    process.stdout.close()


def test_an_unknown_version_is_refused() -> None:
    with pytest.raises(ValueError, match="Postgres 9 is not one of"):
        Sandbox(9)
