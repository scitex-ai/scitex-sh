#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Timestamp: "2025-10-29 07:23:56 (ywatanabe)"
# File: /home/ywatanabe/proj/scitex-code/src/scitex/sh/_execute.py
# ----------------------------------------
from __future__ import annotations

import os

__FILE__ = "./src/scitex/sh/_execute.py"
__DIR__ = os.path.dirname(__FILE__)
# ----------------------------------------

__FILE__ = __file__

import subprocess
import sys
import time

import scitex_logging as slogging

from ._security import validate_command
from ._types import CommandInput, ShellResult

logger = slogging.getLogger(__name__)
# verbose=True echoes the command and relays the child's output verbatim;
# that relay is payload, so it goes through the prefix-free console.
_out = slogging.getPlainConsole(__name__)


class _LineRelay:
    """Relay streamed bytes to the plain console one complete line at a time.

    Chunks from a non-blocking pipe can end mid-line; the tail is held until
    its newline arrives (or ``close()`` flushes it).
    """

    def __init__(self, color: str | None = None) -> None:
        self._color = color
        self._pending = ""

    def _emit(self, line: str) -> None:
        _out.emit(_color(line, self._color) if self._color else line)

    def feed(self, chunk: bytes) -> None:
        text = self._pending + chunk.decode("utf-8", errors="replace")
        *lines, self._pending = text.split("\n")
        for line in lines:
            self._emit(line)

    def close(self) -> None:
        if self._pending:
            self._emit(self._pending)
            self._pending = ""


# Minimal ANSI-color helper — replaces scitex.str.color_text so the package
# is fully standalone. Disables colors when stdout/stderr aren't TTYs or
# NO_COLOR is set (https://no-color.org/).
def _color(text: str, color: str) -> str:
    import os as _os

    if _os.environ.get("NO_COLOR") or not sys.stdout.isatty():
        return text
    codes = {
        "red": "\033[31m",
        "green": "\033[32m",
        "yellow": "\033[33m",
        "blue": "\033[34m",
        "magenta": "\033[35m",
        "cyan": "\033[36m",
        "white": "\033[37m",
    }
    code = codes.get(color, "")
    return f"{code}{text}\033[0m" if code else text


class _StrShim:
    color_text = staticmethod(_color)


class _ScitexShim:
    str = _StrShim()


scitex = _ScitexShim()  # local stand-in for scitex.str.color_text usages below


def execute(
    command_str_or_list: CommandInput,
    verbose: bool = True,
    timeout: int = None,
    stream_output: bool = False,
) -> ShellResult:
    """
    Executes a shell command safely (list format only).

    Parameters:
    - command_str_or_list: Command to execute (must be list format)
    - verbose: Whether to print command and output
    - timeout: Timeout in seconds (None for no timeout)
    - stream_output: Whether to stream output in real-time (default: False)
                     When True, prints output as it's generated instead of waiting
                     for command completion

    Returns:
    - ShellResult dict with stdout, stderr, exit_code, success
    - On timeout, both modes return success=False with a message in stderr.

    Raises:
    - TypeError: If command is a string (not allowed for security)

    Examples:
    - sh(['ls', '-la'])
    - sh(['git', 'status'])
    - sh(['pdflatex', '-interaction=nonstopmode', 'file.tex'], stream_output=True)
    """
    validate_command(command_str_or_list)

    if verbose:
        cmd_display = " ".join(command_str_or_list)
        _out.emit(scitex.str.color_text(f"{cmd_display}", "yellow"))

    if stream_output:
        # Use real-time streaming mode
        return _execute_with_streaming(command_str_or_list, verbose, timeout)
    else:
        # Use buffered mode (original behavior)
        return _execute_buffered(command_str_or_list, verbose, timeout)


def _execute_buffered(
    command_str_or_list: CommandInput, verbose: bool, timeout: int
) -> ShellResult:
    """Execute command with buffered output (original behavior)."""
    process = subprocess.Popen(
        command_str_or_list,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    timed_out = False
    try:
        stdout_bytes, stderr_bytes = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        process.kill()
        # A descendant may hold the pipes open after the child exits.
        try:
            stdout_bytes, stderr_bytes = process.communicate(timeout=0.1)
        except subprocess.TimeoutExpired as exc:
            stdout_bytes = exc.output or b""
            stderr_bytes = exc.stderr or b""
            process.stdout.close()
            process.stderr.close()
            process.wait()
        timeout_msg = f"Command timed out after {timeout} seconds"
        stderr_bytes = stderr_bytes + b"\n" + timeout_msg.encode("utf-8")

    stdout = stdout_bytes.decode("utf-8", errors="replace").strip()
    stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
    exit_code = process.returncode

    result: ShellResult = {
        "stdout": stdout,
        "stderr": stderr,
        "exit_code": exit_code,
        "success": not timed_out and exit_code == 0,
    }

    if verbose:
        if stdout:
            _out.emit(stdout)
        if stderr:
            _out.emit(scitex.str.color_text(stderr, "red"))

    return result


def _execute_with_streaming(
    command_str_or_list: CommandInput, verbose: bool, timeout: int
) -> ShellResult:
    """Execute command with real-time output streaming using select."""

    # Set PYTHONUNBUFFERED for Python scripts and unbuffered mode for shell
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"

    process = subprocess.Popen(
        command_str_or_list,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,  # Unbuffered
        env=env,
    )

    stdout_data = []
    stderr_data = []
    stdout_relay = _LineRelay()
    stderr_relay = _LineRelay(color="red")
    timeout_msg = None
    start_time = time.time()

    # Use non-blocking reads
    import fcntl

    def make_non_blocking(fd):
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)

    make_non_blocking(process.stdout)
    make_non_blocking(process.stderr)

    try:
        while True:
            # Check timeout
            if timeout and (time.time() - start_time) > timeout:
                process.kill()
                process.wait()
                timeout_msg = f"Command timed out after {timeout} seconds"
                # Fall through to drain both non-blocking pipes before returning.

            # Check if process has finished
            poll_result = process.poll()

            # Read available data from stdout
            try:
                chunk = process.stdout.read()
                if chunk:
                    stdout_data.append(chunk)
                    if verbose:
                        stdout_relay.feed(chunk)
            except (IOError, BlockingIOError):
                pass

            # Read available data from stderr
            try:
                chunk = process.stderr.read()
                if chunk:
                    stderr_data.append(chunk)
                    if verbose:
                        stderr_relay.feed(chunk)
            except (IOError, BlockingIOError):
                pass

            # If process finished, do final read and break
            if poll_result is not None:
                # Final read to catch any remaining buffered output
                try:
                    chunk = process.stdout.read()
                    if chunk:
                        stdout_data.append(chunk)
                        if verbose:
                            stdout_relay.feed(chunk)
                except (IOError, BlockingIOError):
                    pass

                try:
                    chunk = process.stderr.read()
                    if chunk:
                        stderr_data.append(chunk)
                        if verbose:
                            stderr_relay.feed(chunk)
                except (IOError, BlockingIOError):
                    pass
                break

            # Small sleep to prevent CPU spinning
            time.sleep(0.05)

    except Exception:
        process.kill()
        raise
    finally:
        process.stdout.close()
        process.stderr.close()
        if verbose:
            stdout_relay.close()
            stderr_relay.close()

    if timeout_msg:
        if verbose:
            logger.error(timeout_msg)
        stderr_data.append(b"\n" + timeout_msg.encode())

    stdout = b"".join(stdout_data).decode("utf-8", errors="replace").strip()
    stderr = b"".join(stderr_data).decode("utf-8", errors="replace").strip()
    exit_code = process.returncode

    result: ShellResult = {
        "stdout": stdout,
        "stderr": stderr,
        "exit_code": exit_code,
        "success": timeout_msg is None and exit_code == 0,
    }

    return result


# EOF
