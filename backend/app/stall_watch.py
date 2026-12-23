"""Find out what freezes the API process.

2026-12-23: twice in a day every request in flight (/api/status, a job panel, the job list) ended at the same second
after 8-9 s, each time when someone opened the site after a quiet stretch. Every part of those requests timed under a
second on its own, so something held the whole process (the event loop, or the GIL) meanwhile. This watchdog makes
the next freeze name its cause: a task on the event loop stamps the time every BEAT seconds; a plain thread checks the
stamp and, when it is more than STALL_SECONDS old, logs every thread's stack once for that stall (app frames first).
It costs one wake-up a second. A freeze of the GIL itself delays the watcher too, so its report then comes right after
the freeze, with the stacks as they were then (the frozen work is usually still on top).
"""

from __future__ import annotations

import asyncio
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

_last_beat = time.monotonic()


async def heartbeat() -> None:
    global _last_beat
    while True:
        _last_beat = time.monotonic()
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
    (loop or asyncio.get_running_loop()).create_task(heartbeat())
    threading.Thread(target=_watch, name="stall-watch", daemon=True).start()
