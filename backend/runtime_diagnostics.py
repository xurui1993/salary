"""Runtime crash diagnostics for the Python backend.

* faulthandler: native crashes (segfault / abort in pandas, openpyxl, lxml ...) and
  fatal errors dump every thread's stack into ``logs/python-faulthandler.log``.
  A real file is used on purpose: the stdout pipe may already be gone when the
  process dies.
* heartbeat: every ``DIAG_HEARTBEAT_SECONDS`` (default 30s) one line with this
  process's memory, system memory and the running full-time payroll task stage is
  printed to stdout (which the Node gateway tees into ``logs/server-*.log``).
"""
from __future__ import annotations

import datetime as dt
import faulthandler
import os
from pathlib import Path
import sys
import threading
from typing import Any

try:
    import psutil
except ImportError:  # pragma: no cover - psutil is in requirements, stay defensive
    psutil = None

_INSTALLED = False
_FAULT_FILE = None
_MB = 1024 * 1024


def _log_dir() -> Path:
    root = Path(__file__).resolve().parent.parent
    path = Path(os.environ.get("DIAG_LOG_DIR") or (root / "logs"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def _emit(message: str) -> None:
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        print(f"[diag {stamp}] {message}", flush=True)
    except Exception:
        pass  # stdout pipe already closed; never let diagnostics break the backend


def _fulltime_stage() -> str:
    module = sys.modules.get("fulltime_queue")
    queue = getattr(module, "_QUEUE_SINGLETON", None) if module else None
    task: dict[str, Any] | None = getattr(queue, "current_task", None) if queue else None
    if not task:
        return "fulltime=idle"
    return (
        f"fulltime={task.get('id', '')[:12]} {task.get('city', '')}/{task.get('month', '')} "
        f"status={task.get('status', '')} progress={task.get('progress', '')} "
        f"action={str(task.get('current_action', ''))[:80]}"
    )


def heartbeat_line() -> str:
    parts: list[str] = [f"pid={os.getpid()}"]
    if psutil is not None:
        try:
            proc = psutil.Process()
            mem = proc.memory_info()
            parts.append(f"py_rss={mem.rss // _MB}MB")
            private = getattr(mem, "private", None)
            if private is not None:
                parts.append(f"py_private={private // _MB}MB")
            parts.append(f"threads={proc.num_threads()}")
            vm = psutil.virtual_memory()
            parts.append(f"sys_avail={vm.available // _MB}MB/{vm.total // _MB}MB ({vm.percent}% used)")
        except Exception as exc:  # pragma: no cover
            parts.append(f"mem_error={exc!r}")
        try:
            sw = psutil.swap_memory()
            parts.append(f"swap_used={sw.used // _MB}MB/{sw.total // _MB}MB")
        except Exception:
            pass  # swap counters may be unavailable (disabled performance counters)
    else:
        parts.append(f"threads={threading.active_count()} (psutil missing)")
    try:
        parts.append(_fulltime_stage())
    except Exception as exc:  # pragma: no cover
        parts.append(f"fulltime_error={exc!r}")
    return "heartbeat " + " ".join(parts)


def _heartbeat_loop(interval: float, stop: threading.Event) -> None:
    while not stop.wait(interval):
        _emit(heartbeat_line())


def install() -> None:
    """Idempotently enable faulthandler and start the heartbeat thread."""
    global _INSTALLED, _FAULT_FILE
    if _INSTALLED:
        return
    _INSTALLED = True
    try:
        fault_path = _log_dir() / "python-faulthandler.log"
        _FAULT_FILE = open(fault_path, "a", encoding="utf-8", buffering=1)
        _FAULT_FILE.write(
            f"\n===== python backend pid={os.getpid()} started "
            f"{dt.datetime.now().isoformat(timespec='seconds')} =====\n"
        )
        _FAULT_FILE.flush()
        faulthandler.enable(file=_FAULT_FILE, all_threads=True)
        _emit(f"faulthandler enabled -> {fault_path}")
    except Exception as exc:
        _emit(f"faulthandler unavailable: {exc!r}")

    try:
        interval = float(os.environ.get("DIAG_HEARTBEAT_SECONDS") or 30)
    except ValueError:
        interval = 30.0
    if interval > 0:
        stop = threading.Event()
        threading.Thread(
            target=_heartbeat_loop, args=(interval, stop), name="diag-heartbeat", daemon=True
        ).start()
        _emit(heartbeat_line())
