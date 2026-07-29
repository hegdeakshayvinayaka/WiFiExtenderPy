"""
utils.py
========

Low-level, cross-platform helper utilities used throughout the WiFi Extender
application.

This module deliberately has **no** dependency on any other project module so it
can be imported from everywhere without creating circular imports. It provides:

* A configured, rotating, thread-safe application logger.
* A safe subprocess runner that never raises on non-zero exit and always
  returns a structured :class:`CommandResult`.
* Small platform / privilege helpers.
* A tiny thread-safe signal-like log broadcaster so the GUI can subscribe to log
  records emitted anywhere in the app.

Everything here is fully type hinted and safe to call from background threads.
"""

from __future__ import annotations

import ctypes
import logging
import logging.handlers
import os
import platform
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Final, Sequence

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

APP_NAME: Final[str] = "WiFiExtender"

#: Subprocess calls that hang are far worse than ones that fail, so every shell
#: invocation gets a hard ceiling.
DEFAULT_TIMEOUT: Final[float] = 30.0


# --------------------------------------------------------------------------- #
# Filesystem helpers
# --------------------------------------------------------------------------- #

def app_data_dir() -> Path:
    """Return a writable per-user directory for configuration and logs.

    The location follows platform conventions:

    * Windows  -> ``%APPDATA%\\WiFiExtender``
    * macOS    -> ``~/Library/Application Support/WiFiExtender``
    * Linux    -> ``$XDG_CONFIG_HOME/WiFiExtender`` or ``~/.config/WiFiExtender``

    The directory (and parents) is created if it does not yet exist.
    """
    system = platform.system()
    if system == "Windows":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif system == "Darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))

    path = base / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def log_file_path() -> Path:
    """Return the absolute path of the rotating log file."""
    return app_data_dir() / f"{APP_NAME.lower()}.log"


# --------------------------------------------------------------------------- #
# Log broadcasting (so the GUI "Logs" window can receive records live)
# --------------------------------------------------------------------------- #

class LogBroadcaster:
    """Thread-safe fan-out of formatted log lines to registered callbacks.

    The GUI registers a callback to append lines to its log widget. Because log
    records may be emitted from worker threads, callbacks are invoked while
    holding a lock but should themselves marshal to the UI thread (the GUI does
    this via Qt signals).
    """

    def __init__(self) -> None:
        self._callbacks: list[Callable[[str], None]] = []
        self._lock = threading.Lock()

    def subscribe(self, callback: Callable[[str], None]) -> None:
        """Register *callback* to receive every subsequent formatted log line."""
        with self._lock:
            self._callbacks.append(callback)

    def unsubscribe(self, callback: Callable[[str], None]) -> None:
        """Remove a previously registered *callback* (no error if absent)."""
        with self._lock:
            if callback in self._callbacks:
                self._callbacks.remove(callback)

    def emit(self, line: str) -> None:
        """Send *line* to every subscriber, swallowing subscriber errors."""
        with self._lock:
            callbacks = list(self._callbacks)
        for callback in callbacks:
            try:
                callback(line)
            except Exception:  # noqa: BLE001 - never let a bad sink kill logging
                pass


#: Global broadcaster instance shared across the app.
LOG_BROADCASTER: Final[LogBroadcaster] = LogBroadcaster()


class _BroadcastHandler(logging.Handler):
    """Logging handler that forwards formatted records to :data:`LOG_BROADCASTER`."""

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D401
        try:
            LOG_BROADCASTER.emit(self.format(record))
        except Exception:  # noqa: BLE001
            self.handleError(record)


_LOGGING_CONFIGURED = False
_LOGGING_LOCK = threading.Lock()


def configure_logging(level: int = logging.INFO) -> logging.Logger:
    """Configure and return the root application logger.

    Idempotent: safe to call multiple times; handlers are attached only once.
    Three sinks are wired up: a rotating file, stderr, and the in-app broadcaster.

    Args:
        level: The minimum log level for the application logger.

    Returns:
        The configured :class:`logging.Logger` named :data:`APP_NAME`.
    """
    global _LOGGING_CONFIGURED
    with _LOGGING_LOCK:
        logger = logging.getLogger(APP_NAME)
        logger.setLevel(level)

        if _LOGGING_CONFIGURED:
            return logger

        fmt = logging.Formatter(
            "%(asctime)s [%(levelname)-7s] %(threadName)-12s %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        # Rotating file handler: 5 files x 1 MB.
        try:
            file_handler = logging.handlers.RotatingFileHandler(
                log_file_path(), maxBytes=1_048_576, backupCount=5, encoding="utf-8"
            )
            file_handler.setFormatter(fmt)
            logger.addHandler(file_handler)
        except OSError:
            # A read-only home directory should not prevent the app from running.
            pass

        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(fmt)
        logger.addHandler(stream_handler)

        broadcast_handler = _BroadcastHandler()
        broadcast_handler.setFormatter(fmt)
        logger.addHandler(broadcast_handler)

        logger.propagate = False
        _LOGGING_CONFIGURED = True
        return logger


def get_logger(name: str | None = None) -> logging.Logger:
    """Return a child logger of the application logger.

    Args:
        name: Optional sub-name, typically ``__name__`` of the calling module.
    """
    configure_logging()
    if name:
        return logging.getLogger(APP_NAME).getChild(name)
    return logging.getLogger(APP_NAME)


# --------------------------------------------------------------------------- #
# Subprocess execution
# --------------------------------------------------------------------------- #

@dataclass(slots=True)
class CommandResult:
    """Structured result of a subprocess invocation.

    Attributes:
        args: The command that was executed.
        returncode: Process exit code (``-1`` if it never ran / timed out).
        stdout: Captured standard output (decoded, stripped of trailing newline).
        stderr: Captured standard error (decoded, stripped of trailing newline).
        timed_out: ``True`` if the process exceeded its timeout and was killed.
        error: Human readable error if the process could not be launched at all.
    """

    args: Sequence[str]
    returncode: int = -1
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        """``True`` iff the command launched, did not time out and exited 0."""
        return self.returncode == 0 and not self.timed_out and self.error is None

    @property
    def output(self) -> str:
        """Combined stdout + stderr, useful for parsing/logging."""
        return "\n".join(part for part in (self.stdout, self.stderr) if part)


def run_command(
    args: Sequence[str],
    *,
    timeout: float = DEFAULT_TIMEOUT,
    check: bool = False,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
) -> CommandResult:
    """Run *args* and return a :class:`CommandResult`, never raising on failure.

    This is the single choke point for every external command the app runs
    (``netsh``, ``nmcli``, ``hostapd``, ``iptables`` …). Centralising it gives us
    uniform logging, timeout handling and error capture.

    Args:
        args: The argv list. The first element is the executable.
        timeout: Seconds before the process is killed. ``0`` disables the timeout.
        check: If ``True``, log a warning on non-zero exit (still no exception).
        input_text: Optional text piped to the process's stdin.
        env: Optional environment overlay merged onto the current environment.

    Returns:
        A populated :class:`CommandResult`.
    """
    logger = get_logger("cmd")
    logger.debug("exec: %s", " ".join(args))

    merged_env: dict[str, str] | None = None
    if env is not None:
        merged_env = {**os.environ, **env}

    # Hide console windows on Windows so shelling out does not flash a terminal.
    creationflags = 0
    if platform.system() == "Windows":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        completed = subprocess.run(  # noqa: S603 - args are controlled internally
            list(args),
            capture_output=True,
            text=True,
            timeout=(timeout or None),
            input=input_text,
            env=merged_env,
            creationflags=creationflags,
        )
    except FileNotFoundError as exc:
        logger.debug("command not found: %s (%s)", args[0], exc)
        return CommandResult(args=args, error=f"executable not found: {args[0]}")
    except subprocess.TimeoutExpired:
        logger.warning("command timed out after %ss: %s", timeout, " ".join(args))
        return CommandResult(args=args, timed_out=True, error="timed out")
    except OSError as exc:  # permission errors etc.
        logger.debug("command failed to start: %s (%s)", args[0], exc)
        return CommandResult(args=args, error=str(exc))

    result = CommandResult(
        args=args,
        returncode=completed.returncode,
        stdout=(completed.stdout or "").strip(),
        stderr=(completed.stderr or "").strip(),
    )

    if check and not result.ok:
        logger.warning(
            "command exited %s: %s\n%s",
            result.returncode,
            " ".join(args),
            result.output,
        )
    return result


def which(executable: str) -> str | None:
    """Return the absolute path to *executable* if on ``PATH``, else ``None``."""
    return shutil.which(executable)


def command_exists(executable: str) -> bool:
    """Return ``True`` if *executable* is available on the system ``PATH``."""
    return which(executable) is not None


# --------------------------------------------------------------------------- #
# Privilege / platform helpers
# --------------------------------------------------------------------------- #

def current_platform() -> str:
    """Return a normalised platform token: ``windows``, ``linux`` or ``macos``."""
    system = platform.system()
    return {"Windows": "windows", "Linux": "linux", "Darwin": "macos"}.get(
        system, system.lower()
    )


def is_admin() -> bool:
    """Return ``True`` if the process holds administrative / root privileges.

    On Windows this queries the Win32 API; on POSIX it checks the effective UID.
    Creating a hotspot almost always requires elevation, so the GUI uses this to
    warn the user early rather than failing deep inside a backend.
    """
    system = platform.system()
    if system == "Windows":
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            return False
    try:
        return os.geteuid() == 0  # type: ignore[attr-defined]
    except AttributeError:
        return False


@dataclass(slots=True)
class Capability:
    """A single yes/no capability with an explanatory reason.

    Used across the app to report *why* something is (un)supported so the GUI can
    show meaningful messages instead of a bare boolean.
    """

    name: str
    supported: bool
    detail: str = ""
    extra: dict[str, str] = field(default_factory=dict)
