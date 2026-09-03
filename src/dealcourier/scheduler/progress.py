"""In-flight scrape progress, for the Schedule tab to poll.

A ricardo scrape is thirty minutes of silence: the dashboard shows nothing
between "run started" and "run finished", so the only way to tell a working
cycle from a wedged one was to open the Logs tab and read.

Deliberately in-memory and deliberately lossy. This is a progress indicator,
not a record — the durable account of what happened is `ScrapeRun` and
`ScrapeRunPlatform`. If the process dies mid-run this state simply vanishes,
which is the correct outcome: there is no progress to report.

Written from the platform threads and read from the web thread, so every access
goes through one lock. The values are plain ints and strings, copied out on
read, so a caller can never observe a half-updated platform.
"""

import threading
from dataclasses import dataclass, field

from dealcourier.timeutil import utc_now


@dataclass
class PlatformProgress:
    platform: str
    terms_total: int = 0
    terms_done: int = 0
    found: int = 0
    new: int = 0
    finished: bool = False


@dataclass
class RunProgress:
    """One cycle, not one hunt.

    Marketplace workers are shared by every hunt, so several hunts are in
    flight at once and there is no single "current" one to name.
    """

    hunts: list[str]
    started_at: object
    platforms: dict[str, PlatformProgress] = field(default_factory=dict)


_lock = threading.Lock()
_current: RunProgress | None = None


def start_cycle(hunts: list[str]) -> None:
    global _current
    with _lock:
        _current = RunProgress(hunts=list(hunts), started_at=utc_now())


def start_platform(platform: str, terms_total: int) -> None:
    with _lock:
        if _current is None:
            return
        _current.platforms[platform] = PlatformProgress(
            platform=platform, terms_total=terms_total
        )


def advance(platform: str, found: int, new: int) -> None:
    """One term finished on one platform."""
    with _lock:
        if _current is None:
            return
        entry = _current.platforms.get(platform)
        if entry is None:
            return
        entry.terms_done += 1
        entry.found += found
        entry.new += new


def finish_platform(platform: str) -> None:
    with _lock:
        if _current is None:
            return
        entry = _current.platforms.get(platform)
        if entry is not None:
            entry.finished = True


def finish_cycle() -> None:
    global _current
    with _lock:
        _current = None


def snapshot() -> dict | None:
    """A copy of the current state, or None when nothing is running."""
    with _lock:
        if _current is None:
            return None

        platforms = [
            {
                "platform": p.platform,
                "terms_total": p.terms_total,
                "terms_done": p.terms_done,
                "found": p.found,
                "new": p.new,
                "finished": p.finished,
            }
            for p in sorted(_current.platforms.values(), key=lambda p: p.platform)
        ]
        # Weighted by term count across platforms rather than averaging their
        # percentages: tutti finishing its 61 terms while ricardo is 5 into 37
        # is not "half done", and ricardo is where the wall-clock actually goes.
        total = sum(p["terms_total"] for p in platforms)
        done = sum(p["terms_done"] for p in platforms)

        started = _current.started_at
        return {
            "hunts": list(_current.hunts),
            # Kept for the current Schedule tab, which shows one name. The
            # redesign's Engine card lists them all.
            "search_item": ", ".join(_current.hunts),
            "started_at": started.isoformat() if started else None,
            "elapsed_seconds": round((utc_now() - started).total_seconds()) if started else 0,
            "platforms": platforms,
            "terms_total": total,
            "terms_done": done,
            "fraction": round(done / total, 4) if total else 0.0,
            "found": sum(p["found"] for p in platforms),
            "new": sum(p["new"] for p in platforms),
        }
