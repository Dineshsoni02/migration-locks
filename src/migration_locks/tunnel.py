"""Reaches a server inside a container that has no network.

`docker exec` starts `nc` inside the container and passes its input and output on. This
module puts a Unix socket in front of that, because a socket file in a private folder is
something libpq can connect to. No port is opened on this computer.
"""

import contextlib
import os
import socket
import struct
import sys
import tempfile
import threading
from collections.abc import Callable
from functools import partial
from pathlib import Path

from migration_locks import docker

_UNIX = 1  # AF_UNIX, which Python doesn't name on Windows
_LONGEST_PATH = 107
_CHUNK = 65536


class Tunnel:
    """Offers a TCP server inside a container on a socket file."""

    def __init__(self, container: str, port: int = 5432) -> None:
        self._command = ("exec", "--interactive", container, "nc", "127.0.0.1", str(port))
        self._folder = tempfile.TemporaryDirectory(prefix="migration-locks-")
        self._listener = _listen(self.directory / f".s.PGSQL.{port}")
        threading.Thread(target=self._serve, daemon=True).start()

    @property
    def directory(self) -> Path:
        """The folder of the socket file, which libpq accepts in place of a host name."""
        return Path(self._folder.name)

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)  # wakes up accept() on Linux
        self._listener.close()
        with contextlib.suppress(OSError):
            self._folder.cleanup()

    def _serve(self) -> None:
        while True:
            client = _accept(self._listener)
            if client is None:
                return
            process = docker.start(*self._command)
            assert process.stdin and process.stdout
            for read, write, close in (
                (client.recv, process.stdin.write, process.stdin.close),
                (process.stdout.read, client.sendall, partial(_hang_up, client)),
            ):
                threading.Thread(target=_copy, args=(read, write, close), daemon=True).start()


def _copy(
    read: Callable[[int], bytes], write: Callable[[bytes], object], close: Callable[[], None]
) -> None:
    with contextlib.suppress(OSError, ValueError):
        while data := read(_CHUNK):
            write(data)
    with contextlib.suppress(OSError):
        close()


def _hang_up(client: socket.socket) -> None:
    """Tell the client that the connection is over.

    On Linux, close() alone has no effect as long as another thread waits in recv().
    """
    with contextlib.suppress(OSError):
        client.shutdown(socket.SHUT_RDWR)
    client.close()


def _listen(path: Path) -> socket.socket:
    name = os.fsencode(path)
    if len(name) > _LONGEST_PATH:
        raise OSError(f"The path of the temporary folder is too long for a socket file: {path}")
    listener = socket.socket(_UNIX, socket.SOCK_STREAM)
    if sys.platform == "win32":
        import ctypes  # noqa: PLC0415

        # Windows and libpq support Unix sockets, but Python's bind() and accept() refuse them.
        address = struct.pack("<H108s", _UNIX, name)
        if ctypes.windll.ws2_32.bind(listener.fileno(), address, len(address)) != 0:
            raise ctypes.WinError(ctypes.windll.ws2_32.WSAGetLastError())
    else:
        listener.bind(str(path))
    listener.listen()
    return listener


def _accept(listener: socket.socket) -> socket.socket | None:
    """Wait for the next client. Returns None once the listener is closed."""
    if sys.platform == "win32":
        import ctypes  # noqa: PLC0415

        accept = ctypes.windll.ws2_32.accept
        accept.argtypes = [ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
        accept.restype = ctypes.c_size_t
        if listener.fileno() < 0:
            return None
        handle = accept(listener.fileno(), None, None)
        if handle == ctypes.c_size_t(-1).value:
            return None
        return socket.socket(_UNIX, socket.SOCK_STREAM, 0, fileno=handle)
    try:
        return listener.accept()[0]
    except OSError:
        return None
