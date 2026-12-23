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
