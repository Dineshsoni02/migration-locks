"""A throwaway Postgres in Docker that can't outlive the program that started it."""

import contextlib
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from secrets import token_hex
from types import TracebackType
from typing import Any, Self

import psycopg

from migration_locks import docker
from migration_locks.errors import NotPossibleError
from migration_locks.tunnel import Tunnel

VERSIONS = (19, 18, 17, 16, 15)

Connection = psycopg.Connection[tuple[Any, ...]]

_READY_SECONDS = 60

_SETTINGS = {
    "listen_addresses": "127.0.0.1",
    "unix_socket_directories": "/tmp",
    # The data is worthless, so nothing has to survive a crash.
    "fsync": "off",
    "synchronous_commit": "off",
    "full_page_writes": "off",
    "max_wal_size": "256MB",
    # Nothing but the migration should take locks or processor time.
    "autovacuum": "off",
    "max_parallel_maintenance_workers": "0",
    "max_parallel_workers_per_gather": "0",
    "jit": "off",
    # Otherwise two scans of the same large table may start at different places.
    "synchronize_seqscans": "off",
}

# The container ends when its input is closed. The operating system closes it when this
# program ends for any reason, so a crash or a kill can't leave a container behind.
_MAIN_PROCESS = """
export PGDATA=/data/db
initdb --username=postgres --auth=trust --no-sync >/dev/null || exit 1
exec 3<&0
postgres "$@" &
server=$!
(cat <&3 >/dev/null; kill -QUIT $server) &
wait $server
"""


class SandboxError(NotPossibleError):
    """The throwaway database can't be started or has stopped."""


class Sandbox:
    """Starts a container on entry and removes it on exit."""

    def __init__(
        self,
        version: int,
        report: Callable[[str], None] = lambda message: None,
        gigabytes: int = 1,
    ) -> None:
        if version not in VERSIONS:
            raise ValueError(f"Postgres {version} is not one of {VERSIONS}")
        self.version = version
        self._memory = f"{gigabytes}g"
        self._disk = f"{gigabytes * 768}m"  # part of the memory, because it is a RAM disk
        self.name = f"migration-locks-{token_hex(4)}"
        self._image = f"postgres:{version}-alpine"
        self._report = report
        self._log: deque[str] = deque(maxlen=30)
        self._process: subprocess.Popen[bytes] | None = None
        self._tunnel: Tunnel | None = None
        self._closed = threading.Event()
        self._closing = threading.Lock()

    def __enter__(self) -> Self:
        try:
            self._start()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.close()

    def connect(self, database: str = "postgres", **settings: str) -> Connection:
        if self._tunnel is None:
            raise SandboxError("The throwaway database is not running.")
        return psycopg.connect(
            host=self._tunnel.directory.as_posix(),
            user="postgres",
            dbname=database,
            autocommit=True,
            prepare_threshold=None,  # or psycopg sends statements of its own now and then
            connect_timeout=15,
            application_name="migration-locks",
            options=" ".join(f"-c {name}={value}" for name, value in settings.items()),
        )

    def create(self, database: str, template: str = "template1") -> None:
        with self.connect() as admin:
            admin.execute(f"CREATE DATABASE {database} TEMPLATE {template} STRATEGY file_copy")

    @contextlib.contextmanager
    def copy(self, database: str) -> Iterator[str]:
        """Copy a database for one run, so that every run starts from the same state."""
        name = f"run_{token_hex(4)}"
        with self.connect() as admin:
            admin.execute(f"CREATE DATABASE {name} TEMPLATE {database} STRATEGY file_copy")
            try:
                yield name
            finally:
                if not self._closed.is_set():
                    admin.execute(f"DROP DATABASE {name} WITH (FORCE)")

    def close(self) -> None:
        """Remove the container. May be called from another thread to stop a running check.

        The running check then fails and calls this as well. It has to wait here until the
        container is really gone.
        """
        self._closed.set()
        with self._closing:
            process, self._process = self._process, None
            tunnel, self._tunnel = self._tunnel, None
            if process is not None:
                docker.run("rm", "--force", self.name)
                if process.stdin is not None:
                    with contextlib.suppress(OSError):
                        process.stdin.close()
                process.wait()
            if tunnel is not None:
                tunnel.close()

    def _start(self) -> None:
        if not docker.run("image", "inspect", self._image)[0]:
            if not docker.run("version")[0]:
                raise SandboxError("Docker is installed but not running. Start it and try again.")
            self._report(f"Downloading {self._image}, only needed once")
            downloaded, output = docker.run("pull", self._image)
            if not downloaded:
                raise SandboxError(f"Docker could not download {self._image}:\n{output}")
        self._report(f"Starting Postgres {self.version}")
        settings = [part for key, value in _SETTINGS.items() for part in ("-c", f"{key}={value}")]
        self._process = docker.start(
            *("run", "--rm", "--interactive", "--name", self.name),
            *("--label", "app=migration-locks"),
            *("--network", "none"),
            *("--memory", self._memory, "--memory-swap", self._memory),
            *("--pids-limit", "200"),
            *("--user", "postgres", "--cap-drop", "ALL", "--read-only"),
            *("--security-opt", "no-new-privileges"),
            *("--tmpfs", f"/data:uid=70,gid=70,mode=0700,size={self._disk}", "--tmpfs", "/tmp"),
            *("--entrypoint", "sh", self._image, "-c", _MAIN_PROCESS, "sh", *settings),
            errors=subprocess.STDOUT,
        )
        threading.Thread(target=self._read_log, args=(self._process,), daemon=True).start()
        self._tunnel = Tunnel(self.name)
        self._wait_until_ready(self._process)

    def _wait_until_ready(self, process: subprocess.Popen[bytes]) -> None:
        deadline = time.monotonic() + _READY_SECONDS
        while time.monotonic() < deadline and not self._closed.is_set():
            if process.poll() is not None:
                raise SandboxError("Postgres did not start:\n" + "\n".join(self._log))
            with contextlib.suppress(psycopg.OperationalError), self.connect():
                return
            time.sleep(0.1)
        if self._closed.is_set():
            raise SandboxError("The check was stopped.")
        raise SandboxError(f"Postgres was not ready after {_READY_SECONDS} seconds.")

    def _read_log(self, process: subprocess.Popen[bytes]) -> None:
        for line in process.stdout or ():
            self._log.append(line.decode(errors="replace").rstrip())
