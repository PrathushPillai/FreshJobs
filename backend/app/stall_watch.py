"""Find out what freezes the API process.

2026-12-23: twice in a day every request in flight (/api/status, a job panel, the job list) ended at the same second
after 8-9 s, each time when someone opened the site after a quiet stretch. Every part of those requests timed under a
second on its own, so something held the whole process (the event loop, or the GIL) meanwhile. This watchdog makes
the next freeze name its cause: a task on the event loop stamps the time every BEAT seconds; a plain thread checks the
stamp and, when it is more than STALL_SECONDS old, logs every thread's stack once for that stall (app frames first).
It costs one wake-up a second. A freeze of the GIL itself delays the watcher too, so its report then comes right after
the freeze, with the stacks as they were then (the frozen work is usually still on top).

2026-12-24: a 9.9 s freeze whose report showed no app code anywhere: by the time the watcher got the GIL the work
was done. So the heartbeat also keeps Python's C-level watchdog armed (`faulthandler.dump_traceback_later`, re-armed
every FAULT_REARM seconds, firing after FAULT_AFTER): it runs without the GIL and writes every thread's stack to
`stall_dumps.log` next to the database while the freeze is still going, naming the thread that holds the GIL.

Its first dump (22:35 UTC, 9.0 s) showed the GIL held by a tiny primary-key read (an auth session row) in a thread:
an allocation there set off Python's full garbage collection, which walks every object the API keeps (place counts,
role suggestions, the H-1B and wage caches) while nothing else runs. So every collection over GC_LOG_SECONDS is
logged with its generation and length ("garbage collection took"), and GC_FREEZE_AFTER seconds after startup, once
the caches are built, `gc.freeze()` moves the objects alive then out of the collector's reach: later full collections
walk only what was made since.
"""

from __future__ import annotations

import asyncio
import faulthandler
import gc
import logging
import sys
import threading
import time
import traceback

log = logging.getLogger(__name__)

BEAT = 0.25
STALL_SECONDS = 2.0
CHECK_EVERY = 0.5
MAX_FRAMES = 12  # per thread, innermost last
FAULT_REARM = 1.0
FAULT_AFTER = 4.0

GC_LOG_SECONDS = 0.5
GC_FREEZE_AFTER = 600.0

_last_beat = time.monotonic()
_gc_started = 0.0
last_gc: dict = {}
_dump_file = None


def _dump_path():
    from pathlib import Path

    from app.config import settings

    if ":memory:" in settings.database_url or not settings.database_url.startswith("sqlite:///"):
        return None
    from app.matching import _models_dir

    return Path(_models_dir()).parent / "stall_dumps.log"


async def heartbeat() -> None:
    global _last_beat
    armed = 0.0
    while True:
        _last_beat = time.monotonic()
        if _dump_file is not None and _last_beat - armed >= FAULT_REARM:
            armed = _last_beat
            faulthandler.dump_traceback_later(FAULT_AFTER, repeat=False, file=_dump_file)
        await asyncio.sleep(BEAT)


def stacks(skip: int | None = None) -> str:
    """Every thread's stack, the threads with app code first, at most MAX_FRAMES frames each."""
    names = {t.ident: t.name for t in threading.enumerate()}
    parts: list[tuple[int, str]] = []
    for ident, frame in sys._current_frames().items():
        if ident == skip:
            continue
        lines = traceback.format_stack(frame)[-MAX_FRAMES:]
        text = "".join(lines)
        idle = not any("/app/" in ln or "\\app\\" in ln for ln in lines)
        parts.append((1 if idle else 0, f"--- thread {names.get(ident, ident)}\n{text}"))
    return "\n".join(p for _, p in sorted(parts, key=lambda p: p[0]))


def _gc_timer(phase: str, info: dict) -> None:
    """gc.callbacks hook: time each collection; log the slow ones."""
    global _gc_started
    if phase == "start":
        _gc_started = time.perf_counter()
        return
    took = time.perf_counter() - _gc_started
    if took >= GC_LOG_SECONDS:
        last_gc.update(at=time.time(), seconds=round(took, 2), generation=info.get("generation"),
                       collected=info.get("collected"))
        log.warning("garbage collection took %.1fs (generation %s, %s collected, %s frozen objects)", took,
                    info.get("generation"), info.get("collected"), gc.get_freeze_count())


def _freeze_later(delay: float) -> None:
    time.sleep(delay)
    gc.collect()
    gc.freeze()
    log.info("gc.freeze(): %s objects are no longer walked by full collections", gc.get_freeze_count())


def _watch() -> None:
    me = threading.get_ident()
    reported_for = 0.0
    while True:
        time.sleep(CHECK_EVERY)
        lag = time.monotonic() - _last_beat
        if lag > STALL_SECONDS and _last_beat != reported_for:
            reported_for = _last_beat
            log.warning("event loop stalled %.1fs; thread stacks:\n%s", lag, stacks(skip=me))


def start(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Start the heartbeat on the running loop and the watcher thread (once)."""
    global _dump_file
    try:
        path = _dump_path()
        if path is not None:
            _dump_file = open(path, "a", buffering=1)  # noqa: SIM115 - kept open for the C watchdog
    except OSError:
        _dump_file = None
    if _gc_timer not in gc.callbacks:
        gc.callbacks.append(_gc_timer)
    if _dump_file is not None:  # the live server, not tests
        threading.Thread(target=_freeze_later, args=(GC_FREEZE_AFTER,), name="gc-freeze", daemon=True).start()
    (loop or asyncio.get_running_loop()).create_task(heartbeat())
    threading.Thread(target=_watch, name="stall-watch", daemon=True).start()
