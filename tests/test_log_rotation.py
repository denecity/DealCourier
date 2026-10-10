"""Log rotation under Windows file locking.

Two failures conspired on 2026-09-26: the dashboard's SSE tail held the log
file open, which on Windows makes os.rename fail outright, and the stdlib
handler turned that one failed rename into a dropped record plus a traceback
for every subsequent log line. Both sides are covered here.
"""

import asyncio
import logging
import os
import time
from pathlib import Path

from dealcourier.logging_setup import ResilientTimedRotatingFileHandler
from dealcourier.web.routers import logs as logs_router


def _handler(path: Path) -> ResilientTimedRotatingFileHandler:
    h = ResilientTimedRotatingFileHandler(
        path, when="midnight", backupCount=3, encoding="utf-8"
    )
    h.setFormatter(logging.Formatter("%(message)s"))
    # Due one second ago, so the next record rolls over into a real, valid
    # yesterday-dated filename (rolloverAt = 0 would send strftime a negative
    # timestamp and fail for an unrelated reason).
    h.rolloverAt = int(time.time()) - 1
    return h


def _record(msg: str) -> logging.LogRecord:
    return logging.LogRecord("t", logging.INFO, __file__, 1, msg, None, None)


def _blocked(src, dst):
    """Stand in for what Windows does when another process holds the file."""
    raise PermissionError(32, "The process cannot access the file")


# ─── The handler ──────────────────────────────────────────────────────

def test_a_blocked_rotation_does_not_lose_the_record(tmp_path):
    """The whole point: a rename it is not allowed to do must not cost data."""
    path = tmp_path / "app.log"
    handler = _handler(path)
    handler.rotate = _blocked
    try:
        handler.emit(_record("during"))
        handler.emit(_record("after"))
    finally:
        handler.close()

    written = path.read_text(encoding="utf-8")
    # Both of these the stdlib handler silently threw away via handleError.
    assert "during" in written
    assert "after" in written


def test_a_blocked_rotation_is_not_retried_on_every_record(tmp_path):
    """One failure per window, not one per log line -- that was the log flood."""
    path = tmp_path / "app.log"
    handler = _handler(path)
    attempts = []

    def boom(src, dst):
        attempts.append(dst)
        _blocked(src, dst)

    handler.rotate = boom
    try:
        for i in range(25):
            handler.emit(_record(f"line {i}"))
    finally:
        handler.close()

    assert len(attempts) == 1, f"retried the rename {len(attempts)} times"
    assert handler.rolloverAt > time.time(), "rolloverAt must advance past the window"
    assert path.read_text(encoding="utf-8").count("line ") == 25


def test_rotation_still_happens_normally(tmp_path):
    """The resilience must not have cost us the rotation itself."""
    path = tmp_path / "app.log"
    path.write_text("yesterday\n", encoding="utf-8")
    handler = _handler(path)
    try:
        handler.emit(_record("today"))
    finally:
        handler.close()

    rotated = [p for p in tmp_path.iterdir() if p.name.startswith("app.log.")]
    assert len(rotated) == 1, [p.name for p in tmp_path.iterdir()]
    assert "yesterday" in rotated[0].read_text(encoding="utf-8")
    assert "today" in path.read_text(encoding="utf-8")


# ─── The tail ─────────────────────────────────────────────────────────

class _NoSleep:
    """`logs` module's asyncio, with sleep() made instant.

    Only the module's own reference is replaced, so asyncio.wait_for in the
    test itself still behaves normally.
    """

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, _seconds):
        await asyncio.sleep(0)


def _line(msg: str) -> str:
    return f"2026-09-27 00:00:01 | INFO    | main | dealcourier | {msg}\n"


def _append(path: Path, text: str) -> None:
    # Closed immediately: an open append handle would itself block the rename.
    with path.open("a", encoding="utf-8") as f:
        f.write(text)


async def _drain(gen, n):
    """Pull up to `n` events off the SSE generator."""
    out = []
    for _ in range(n):
        try:
            out.append(await asyncio.wait_for(gen.__anext__(), timeout=5))
        except (StopAsyncIteration, asyncio.TimeoutError):
            break
    return out


def test_tailing_the_log_does_not_block_rotation(tmp_path, monkeypatch):
    """The regression: a live Logs tab must not wedge the midnight rename."""
    path = tmp_path / "app.log"
    path.write_text("seed\n", encoding="utf-8")
    monkeypatch.setattr(logs_router, "_log_path", lambda: path)
    monkeypatch.setattr(logs_router, "asyncio", _NoSleep())

    async def scenario():
        gen = (await logs_router.stream_logs()).body_iterator
        try:
            # One tick first: the generator is lazy, and only starts tailing
            # from the end of the file once it is actually iterated.
            await _drain(gen, 1)

            _append(path, _line("late night"))
            events = await _drain(gen, 4)
            assert any("late night" in e for e in events), events

            # With the old implementation this raised PermissionError(32)
            # because the generator still held the file open.
            os.rename(path, tmp_path / "app.log.2026-09-26")
        finally:
            await gen.aclose()

    asyncio.run(scenario())


def test_tail_follows_the_new_file_after_rotation(tmp_path, monkeypatch):
    path = tmp_path / "app.log"
    path.write_text("x" * 5000 + "\n", encoding="utf-8")
    monkeypatch.setattr(logs_router, "_log_path", lambda: path)
    monkeypatch.setattr(logs_router, "asyncio", _NoSleep())

    async def scenario():
        gen = (await logs_router.stream_logs()).body_iterator
        try:
            await _drain(gen, 1)

            os.rename(path, tmp_path / "app.log.2026-09-26")
            # The fresh file is shorter than how far we had read, so the tail
            # must restart at its start rather than skip the new day.
            path.write_text(_line("new day"), encoding="utf-8")

            events = await _drain(gen, 5)
            assert any("new day" in e for e in events), events
        finally:
            await gen.aclose()

    asyncio.run(scenario())
