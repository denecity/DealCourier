"""Log API backed by the rotating log file.

Both endpoints parse `dealcourier.log` (written by the
``TimedRotatingFileHandler`` configured in ``logging_setup.py``) instead of
querying a database table. This avoids the SQLite read/write lock
contention that previously dropped log rows from the web UI during
long, low-frequency scrape phases (e.g. ricardo's 30s inter-request
delay): the file handler is unaffected by whatever the rest of the
application is doing, so every log record reaches the file.

Line format (must match ``logging_setup.FILE_FORMAT``):

    %(asctime)s | %(levelname)-7s | %(threadName)-14s | %(name)s | %(message)s

e.g. ``2026-07-16 20:21:10 | INFO    | eval-1         | dealcourier.pipeline | ...``

Lines written before the thread column was added still parse -- the thread
group is optional, so historical log files keep working.
"""

import asyncio
import json
import os
import re
from pathlib import Path

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse

from dealcourier.config import get_config
from dealcourier.web.auth import require_admin

# Admin only: the log names every user and every hunt.
router = APIRouter(tags=["logs"], dependencies=[Depends(require_admin)])

# Cap on how many lines /api/logs reads from the file to keep the
# endpoint cheap even after a long-running process has produced a
# very large current log file.
MAX_HISTORY_LINES = 20000

# Matches the file-handler formatter. Level and thread are space-padded, so
# both are stripped after capture. The thread column is optional so log files
# written before it was introduced still parse instead of vanishing from the UI.
LOG_LINE_RE = re.compile(
    r"^(?P<timestamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})"
    r" \| (?P<level>\w+)\s*"
    r"(?: \| (?P<thread>[^|]*?)\s*)?"
    r" \| (?P<logger>[\w.]+?)\s*"
    r" \| (?P<message>.*)$"
)


def _log_path() -> Path:
    return Path(get_config().log_file)


def _parse_line(line: str) -> dict | None:
    m = LOG_LINE_RE.match(line.rstrip("\r\n"))
    if not m:
        return None
    return {
        "timestamp": m.group("timestamp"),
        "level": m.group("level"),
        "thread": (m.group("thread") or "").strip(),
        "logger": m.group("logger").strip(),
        "message": m.group("message"),
    }


def _iter_lines(path: Path):
    """Yield parsed log entries from the file, newest first.

    Reads at most ``MAX_HISTORY_LINES`` lines from the tail of the file
    to bound memory/time for very large current log files.
    """
    if not path.exists():
        return
    with path.open("r", encoding="utf-8", errors="replace") as f:
        # Read the tail efficiently: seek to end, then back by a chunk
        # until we have at most MAX_HISTORY_LINES lines.
        f.seek(0, os.SEEK_END)
        size = f.tell()
        chunk = 1 << 16  # 64 KiB
        pos = size
        buf = ""
        lines: list[str] = []
        while pos > 0 and len(lines) <= MAX_HISTORY_LINES:
            read = min(chunk, pos)
            pos -= read
            f.seek(pos)
            data = f.read(read)
            buf = data + buf
            parts = buf.split("\n")
            # First element is a partial line (unless pos == 0); keep it
            # buffered for the next iteration.
            buf = parts[0]
            lines = parts[1:] + lines
        if buf:
            lines = [buf] + lines
        # Trim to the cap (we may have overshot by one chunk).
        lines = lines[-MAX_HISTORY_LINES:]
        for line in reversed(lines):
            if line:
                entry = _parse_line(line)
                if entry:
                    yield entry


_LISTING = re.compile(r"\blisting (\d+)")


def run_lines(start: str, end: str, thread: str, listing_ids: set[int], until: str) -> list[dict]:
    """One run's log, oldest first: what its connector thread logged between
    `start` and `end`, and whatever later (up to `until`) names one of the
    listings it brought in -- their judgements, failures. Times are the log
    file's local "YYYY-MM-DD HH:MM:SS"; only the current file is read."""
    out = []
    for e in _iter_lines(_log_path()):
        if e["timestamp"] < start:
            break
        if e["timestamp"] > until:
            continue
        mine = e["thread"] == thread and e["timestamp"] <= end
        named = any(int(i) in listing_ids for i in _LISTING.findall(e["message"]))
        if mine or named:
            out.append(e)
    return out[::-1]


@router.get("/logs")
def get_logs(
    level: str | None = None,
    search: str | None = None,
    page: int = Query(1, ge=1),
    per_page: int = Query(100, ge=1, le=500),
):
    """Paginated historical logs, newest first, read from the log file."""
    level_u = level.upper() if level else None
    entries_all = list(_iter_lines(_log_path()))

    filtered = []
    for e in entries_all:
        if level_u and e["level"] != level_u:
            continue
        if search and search not in e["message"] and search not in e["logger"]:
            continue
        filtered.append(e)

    total = len(filtered)
    start = (page - 1) * per_page
    end = start + per_page
    page_entries = filtered[start:end]

    # Synthesize a monotonically-increasing id for frontend compatibility
    # (the previous DB-backed endpoint returned row ids). Use the index
    # within the filtered set so it is stable within a single response.
    return {
        "total": total,
        "page": page,
        "per_page": per_page,
        "entries": [
            {
                "id": start + i,
                "timestamp": e["timestamp"],
                "level": e["level"],
                "thread": e["thread"],
                "logger": e["logger"],
                "message": e["message"],
            }
            for i, e in enumerate(page_entries)
        ],
    }


@router.get("/logs/stream")
async def stream_logs():
    """SSE endpoint for live log tailing straight from the log file."""

    async def event_generator():
        path = _log_path()
        # Start at the current end of the file: the page loads its history from
        # /api/logs and only wants what arrives after that.
        offset = _file_size(path) or 0
        identity = _file_identity(path)
        buf = b""

        while True:
            emitted = False
            size = _file_size(path)

            if size is None:
                # File missing (e.g. briefly, mid-rotation); look again next tick.
                identity = None
                yield ": keepalive\n\n"
                await asyncio.sleep(1)
                continue

            current = _file_identity(path)
            # Rotation replaces the file, which shows up either as a different
            # file behind the same path or as one shorter than how far we had
            # already read. Restart from the beginning of the new file so the
            # first records after midnight are not skipped.
            if current != identity or size < offset:
                identity = current
                offset = 0
                buf = b""

            if size > offset:
                try:
                    chunk, offset = _read_from(path, offset)
                except OSError:
                    yield ": keepalive\n\n"
                    await asyncio.sleep(1)
                    continue

                buf += chunk
                # Only complete lines are decoded, so a multi-byte character
                # straddling two reads is never cut in half.
                if b"\n" in buf:
                    *lines, buf = buf.split(b"\n")
                    for raw in lines:
                        entry = _parse_line(raw.decode("utf-8", "replace"))
                        if entry is None:
                            continue
                        yield f"data: {json.dumps(entry)}\n\n"
                        emitted = True

            if not emitted:
                # Keep the connection alive through quiet periods.
                yield ": keepalive\n\n"

            await asyncio.sleep(1)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


def _file_size(path: Path) -> int | None:
    """Current size of `path`, or None if it cannot be stat-ed."""
    try:
        return path.stat().st_size
    except OSError:
        return None


def _file_identity(path: Path) -> tuple | None:
    """Identity of whatever `path` points at now, for rotation detection."""
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _read_from(path: Path, offset: int) -> tuple[bytes, int]:
    """Read `path` from `offset` to EOF, closing it again immediately.

    The file is deliberately NOT held open between polls. On Windows a plain
    open() withholds FILE_SHARE_DELETE, so a handle kept here makes the log
    handler's midnight os.rename fail with WinError 32 -- and a blocked
    rotation used to drop every subsequent log record (see
    logging_setup.ResilientTimedRotatingFileHandler). Reopening once a second
    costs nothing and keeps the log rotatable while the UI is tailing it.
    """
    with path.open("rb") as f:
        f.seek(offset)
        return f.read(), f.tell()
