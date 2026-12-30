"""IDE crash reporting, secret redaction, and crash-file rotation.

Headless-safe runtime module (no PyQt6 / UI dependencies). Captures unhandled
Python exceptions into structured JSON crash reports and optionally enables
``faulthandler`` for native crash diagnostics.
"""

from __future__ import annotations

import faulthandler
import json
import os
import platform
import re
import sys
import threading
import traceback
from datetime import datetime, timezone
from pathlib import Path
from types import TracebackType
from typing import Any, Callable, IO
from uuid import uuid4

MAX_CRASH_REPORTS = 20
CRASH_FILE_PREFIX = "crash_"
CRASH_FILE_SUFFIX = ".json"

_AUTH_SCHEME_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_AP_PAT_RE = re.compile(r"\bap_pat_[A-Za-z0-9._-]+\b")
_URL_CRED_RE = re.compile(r"(://)([^/\s:@]+):([^/\s@]+)@")
_KV_SECRET_RE = re.compile(
    r"""(?ix)
    (?P<prefix>
        (?:["']?(?:[a-z0-9_-]*?(?:password|passwd|secret|api[_-]?key|token))["']?)
        \s*(?:=|:)\s*
    )
    (?:
        (?P<q>["'])
        (?!\[REDACTED)
        (?P<qval>(?:\\.|(?!(?P=q))[^\r\n])*)
        (?P=q)
        |
        (?!\[REDACTED)
        (?P<uval>[^\s"'&,;)}\]]+)
    )
    """
)

ExcepthookType = Callable[
    [type[BaseException], BaseException, TracebackType | None], Any
]
ThreadExcepthookType = Callable[[threading.ExceptHookArgs], Any]

_fault_file_handle: IO[str] | None = None
_installed_hook: ExcepthookType | None = None
_previous_hook: ExcepthookType | None = None
_installed_thread_hook: ThreadExcepthookType | None = None
_previous_thread_hook: ThreadExcepthookType | None = None


def default_crash_dir() -> Path:
    """Return the default directory for AutoPilot crash reports."""
    override = (os.environ.get("AUTOPILOT_CRASH_DIR") or "").strip()
    if override:
        return Path(override)
    return Path.home() / ".autopilot" / "crashes"


def redact_secrets(text: str) -> str:
    """Redact credentials, tokens, and secret key-value pairs from text."""
    if not text:
        return ""
    redacted = str(text)
    redacted = _AUTH_SCHEME_RE.sub(r"\1 [REDACTED]", redacted)
    redacted = _AP_PAT_RE.sub("[REDACTED_PAT]", redacted)
    redacted = _URL_CRED_RE.sub(r"\1[REDACTED]:[REDACTED]@", redacted)
    redacted = _KV_SECRET_RE.sub(
        lambda m: f"{m.group('prefix')}{m.group('q') or ''}[REDACTED]{m.group('q') or ''}",
        redacted,
    )
    return redacted


def _prune_crash_reports(crash_dir: Path, max_reports: int) -> None:
    if max_reports <= 0:
        return
    reports = [
        p
        for p in crash_dir.iterdir()
        if p.is_file()
        and p.name.startswith(CRASH_FILE_PREFIX)
        and p.name.endswith(CRASH_FILE_SUFFIX)
    ]
    if len(reports) <= max_reports:
        return

    def _sort_key(path: Path) -> tuple[int, str]:
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            mtime_ns = 0
        return (mtime_ns, path.name)

    reports.sort(key=_sort_key, reverse=True)
    for stale in reports[max_reports:]:
        try:
            stale.unlink()
        except OSError:
            pass


def write_crash_report(
    exc_type: type[BaseException],
    exc_value: BaseException,
    exc_tb: TracebackType | None,
    *,
    crash_dir: Path | None = None,
    max_reports: int = MAX_CRASH_REPORTS,
) -> Path:
    """Write a redacted JSON crash report and prune reports beyond ``max_reports``."""
    target_dir = Path(crash_dir) if crash_dir is not None else default_crash_dir()
    target_dir.mkdir(parents=True, exist_ok=True)

    now = datetime.now(timezone.utc)
    exc_name = exc_type.__name__ if isinstance(exc_type, type) else str(exc_type)
    raw_tb = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))

    payload = {
        "timestamp": now.isoformat(),
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "exception_type": redact_secrets(exc_name),
        "message": redact_secrets(str(exc_value)),
        "traceback": redact_secrets(raw_tb),
    }

    stamp = now.strftime("%Y%m%dT%H%M%S%fZ")
    filename = f"{CRASH_FILE_PREFIX}{stamp}_{os.getpid()}_{uuid4().hex[:8]}{CRASH_FILE_SUFFIX}"
    report_path = target_dir / filename
    report_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    _prune_crash_reports(target_dir, max_reports)
    return report_path


def _close_faulthandler_file() -> None:
    global _fault_file_handle
    if _fault_file_handle is not None:
        try:
            if faulthandler.is_enabled():
                faulthandler.disable()
        except (OSError, RuntimeError):
            pass
        try:
            _fault_file_handle.close()
        except OSError:
            pass
        _fault_file_handle = None


def install_crash_handler(
    *,
    crash_dir: Path | None = None,
    enable_faulthandler: bool = True,
    max_reports: int = MAX_CRASH_REPORTS,
) -> Path:
    """Register ``faulthandler`` and a non-destructive ``sys.excepthook`` wrapper.

    Returns the resolved crash report directory.
    """
    global _fault_file_handle, _installed_hook, _previous_hook
    global _installed_thread_hook, _previous_thread_hook

    target_dir = Path(crash_dir) if crash_dir is not None else default_crash_dir()
    target_dir.mkdir(parents=True, exist_ok=True)

    if enable_faulthandler:
        _close_faulthandler_file()
        fault_path = target_dir / "faulthandler.log"
        try:
            handle = fault_path.open("a", encoding="utf-8")
            faulthandler.enable(file=handle, all_threads=True)
            _fault_file_handle = handle
        except (OSError, RuntimeError, ValueError):
            _close_faulthandler_file()

    current_hook = sys.excepthook
    if _installed_hook is not None and current_hook is _installed_hook and _previous_hook is not None:
        previous = _previous_hook
    else:
        previous = current_hook

    def _crash_excepthook(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> Any:
        if not (isinstance(exc_type, type) and issubclass(exc_type, KeyboardInterrupt)):
            try:
                write_crash_report(
                    exc_type,
                    exc_value,
                    exc_tb,
                    crash_dir=target_dir,
                    max_reports=max_reports,
                )
            except (OSError, ValueError, TypeError, RuntimeError):
                pass
        return previous(exc_type, exc_value, exc_tb)

    _previous_hook = previous
    _installed_hook = _crash_excepthook
    sys.excepthook = _crash_excepthook

    current_thread_hook = threading.excepthook
    if (
        _installed_thread_hook is not None
        and current_thread_hook is _installed_thread_hook
        and _previous_thread_hook is not None
    ):
        prev_thread_hook = _previous_thread_hook
    else:
        prev_thread_hook = current_thread_hook

    def _crash_thread_excepthook(args: threading.ExceptHookArgs) -> Any:
        exc_type = args.exc_type
        exc_value = args.exc_value
        exc_tb = args.exc_traceback
        if (
            exc_type is not None
            and exc_value is not None
            and not (isinstance(exc_type, type) and issubclass(exc_type, KeyboardInterrupt))
        ):
            try:
                write_crash_report(
                    exc_type,
                    exc_value,
                    exc_tb,
                    crash_dir=target_dir,
                    max_reports=max_reports,
                )
            except (OSError, ValueError, TypeError, RuntimeError):
                pass
        if prev_thread_hook is not None:
            return prev_thread_hook(args)
        return None

    _previous_thread_hook = prev_thread_hook
    _installed_thread_hook = _crash_thread_excepthook
    threading.excepthook = _crash_thread_excepthook
    return target_dir


def uninstall_crash_handler() -> None:
    """Restore the previous ``sys.excepthook`` / ``threading.excepthook`` and close faulthandler log."""
    global _installed_hook, _previous_hook, _installed_thread_hook, _previous_thread_hook
    if _installed_hook is not None and sys.excepthook is _installed_hook and _previous_hook is not None:
        sys.excepthook = _previous_hook
    _installed_hook = None
    _previous_hook = None
    if (
        _installed_thread_hook is not None
        and threading.excepthook is _installed_thread_hook
        and _previous_thread_hook is not None
    ):
        threading.excepthook = _previous_thread_hook
    _installed_thread_hook = None
    _previous_thread_hook = None
    _close_faulthandler_file()
