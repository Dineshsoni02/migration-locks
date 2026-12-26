"""Runs the docker command line."""

import subprocess
import sys

from migration_locks.errors import NotPossibleError


class DockerMissingError(NotPossibleError):
    """There is no docker command on this computer."""


def start(*arguments: str, errors: int = subprocess.DEVNULL) -> "subprocess.Popen[bytes]":
    """Start docker with an open input and output, out of reach of a Ctrl+C in this terminal.

    The program itself gets the Ctrl+C and then ends its containers in order.
    """
    command = ["docker", *arguments]
    pipe = subprocess.PIPE
    try:
        if sys.platform == "win32":
            flags = subprocess.CREATE_NO_WINDOW
            return subprocess.Popen(
                command, bufsize=0, stdin=pipe, stdout=pipe, stderr=errors, creationflags=flags
            )
        return subprocess.Popen(
            command, bufsize=0, stdin=pipe, stdout=pipe, stderr=errors, start_new_session=True
        )
    except FileNotFoundError as error:
        raise DockerMissingError("Docker is not installed. This tool needs it.") from error


def run(*arguments: str) -> tuple[bool, str]:
    """Run docker to its end and return whether it succeeded and what it printed."""
    process = start(*arguments, errors=subprocess.STDOUT)
    output, _ = process.communicate()
    return process.returncode == 0, output.decode(errors="replace").strip()
