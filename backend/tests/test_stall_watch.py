import asyncio
import logging
import time

from app import stall_watch


def test_a_blocked_event_loop_is_reported_with_the_blocking_stack(caplog, monkeypatch):
    monkeypatch.setattr(stall_watch, "STALL_SECONDS", 0.3)
    monkeypatch.setattr(stall_watch, "CHECK_EVERY", 0.05)

    def blocking_work():
        time.sleep(0.8)  # stands in for whatever freezes the loop

    async def main():
        stall_watch.start()
        await asyncio.sleep(0.3)
        blocking_work()
        await asyncio.sleep(0.2)

    with caplog.at_level(logging.WARNING, logger="app.stall_watch"):
        asyncio.run(main())
    stalls = [r.getMessage() for r in caplog.records if "event loop stalled" in r.getMessage()]
    assert len(stalls) == 1 and "blocking_work" in stalls[0]


def test_a_freeze_that_holds_the_gil_is_dumped_by_the_c_watchdog(tmp_path, monkeypatch):
    """faulthandler writes every thread's stack while the freeze is still going (2026-12-24)."""
    import asyncio
    import faulthandler
    import time

    from app import stall_watch

    out = open(tmp_path / "stall_dumps.log", "w+")
    monkeypatch.setattr(stall_watch, "_dump_file", out)
    monkeypatch.setattr(stall_watch, "FAULT_REARM", 0.05)
    monkeypatch.setattr(stall_watch, "FAULT_AFTER", 0.3)

    async def run():
        beat = asyncio.create_task(stall_watch.heartbeat())
        await asyncio.sleep(0.2)
        time.sleep(0.8)  # the loop (and here the GIL) is held, as in a freeze
        beat.cancel()

    try:
        asyncio.run(run())
    finally:
        faulthandler.cancel_dump_traceback_later()
    out.flush()
    out.seek(0)
    text = out.read()
    out.close()
    assert "Timeout" in text and "test_a_freeze_that_holds_the_gil" in text


def test_a_slow_garbage_collection_is_logged(caplog, monkeypatch):
    import gc
    import logging

    from app import stall_watch

    monkeypatch.setattr(stall_watch, "GC_LOG_SECONDS", 0.0)
    gc.callbacks.append(stall_watch._gc_timer)
    try:
        with caplog.at_level(logging.WARNING, logger="app.stall_watch"):
            gc.collect()
    finally:
        gc.callbacks.remove(stall_watch._gc_timer)
    assert "garbage collection took" in caplog.text
    assert stall_watch.last_gc["generation"] == 2
