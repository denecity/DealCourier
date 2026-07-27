"""Backfill `is_relevant` for listings evaluated before the field existed.

Only touches listings that already reached the model (`evaluated = 1`) and have
no relevance verdict yet. Prefiltered listings are skipped by design — they were
rejected on price without ever being seen by the model, so they carry no
relevance signal and re-evaluating them would spend tokens the prefilter exists
to save.

**This costs real API spend** — one evaluation call per listing. Run --dry-run
first to see the count, then --limit 20 to measure your actual throughput before
committing to the whole set.

Listings are dispatched concurrently: one call takes ~30s wall-clock but almost
all of that is waiting on the provider, so 12 in flight finishes ~12x sooner
without doing more work. The ceiling is your provider's rate limit, not this
script — if failures spike, lower --workers.

Usage:
    uv run python scripts/backfill_relevance.py --dry-run
    uv run python scripts/backfill_relevance.py --limit 20      # measure first
    uv run python scripts/backfill_relevance.py                 # all of them
    uv run python scripts/backfill_relevance.py --workers 20    # push harder
"""

import argparse
import logging
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from sqlalchemy import func, select

from dealcourier.ai.prompts import seed_default_prompts
from dealcourier.config import load_config
from dealcourier.db.engine import get_session, init_db
from dealcourier.db.models import Listing
from dealcourier.logging_setup import supports_colour

# ─── Progress display ─────────────────────────────────────────────────────

_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
_FULL = "⣿"      # all eight dots
_HALF = "⡇"      # left dot column only
_TRACK = "⣀"     # bottom row only, reads as a rail under the unfilled part
_RESET, _DIM, _BOLD = "\033[0m", "\033[2m", "\033[1m"


def _duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds >= 3600:
        return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"
    if seconds >= 60:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds}s"


class Progress:
    """A braille progress bar for a run measured in tens of minutes.

    Braille gives twice the horizontal resolution of block characters at the
    same width — each cell is two dot columns — so the bar visibly moves on
    every couple of listings instead of sitting still for a minute at a time.

    Redraws in place on one line. Falls back to periodic plain lines when
    stdout isn't a terminal, so piping to a file doesn't produce megabytes of
    escape codes.
    """

    def __init__(self, total: int, width: int = 30, stream=sys.stdout, live=None):
        self.total = total
        self.width = width
        self.stream = stream
        # `live` is overridable because the Windows branch of supports_colour
        # probes the process's own stdout handle rather than `stream`, so it
        # can't answer the question for an arbitrary stream.
        self.live = supports_colour(stream) if live is None else live
        self.started = time.monotonic()
        self.done = self.failed = self.relevant = self.no_verdict = 0
        self.tick = 0
        self._lock = threading.Lock()

    @property
    def processed(self) -> int:
        return self.done + self.failed

    def _bar(self, width: int) -> str:
        fraction = self.processed / self.total if self.total else 1.0
        halves = round(fraction * width * 2)
        full, half = divmod(halves, 2)
        filled = _FULL * full + (_HALF if half else "")
        # A distinct glyph for the track, not just a dimmed _FULL. Dim alone is
        # too subtle in some terminals and vanishes entirely when the line is
        # copied or logged -- a 1%-done bar then reads as finished.
        empty = _TRACK * (width - full - half)
        if not self.live:
            return filled + empty
        return f"{_BOLD}{filled}{_RESET}{_DIM}{empty}{_RESET}"

    def _stat_options(self) -> list[str]:
        """Progressively shorter renderings of the counters, longest first.

        The line must never wrap: wrapping breaks \\r redraw and leaves the
        terminal scrolling garbage, which is how an ETA ended up cut off
        mid-word during a real run. So `_line` walks these until one fits.
        """
        elapsed = time.monotonic() - self.started
        pct = self.processed / self.total * 100 if self.total else 100.0
        count = f"{pct:5.1f}%  {self.processed}/{self.total}"

        # Below a second of samples the rate is noise (and the ETA absurd), so
        # say nothing rather than something wrong.
        if self.processed and elapsed > 1:
            rate = f"{self.processed / elapsed * 60:.0f}/min"
            eta = f"ETA {_duration((self.total - self.processed) * elapsed / self.processed)}"
        else:
            rate = eta = ""

        # "no verdict" is surfaced live, not just in the summary. It was only in
        # the summary once while 710 listings were re-evaluated for nothing, and
        # every visible counter looked healthy the whole way.
        blank = f" · no verdict {self.no_verdict}" if self.no_verdict else ""
        counters = f"ok {self.done} · fail {self.failed} · relevant {self.relevant}{blank}"
        timing = "  ".join(p for p in (rate, eta) if p)

        return [
            f"{count}  {counters}  {timing}".rstrip(),
            f"{count}  {counters}",
            f"{count}  {eta}".rstrip(),
            count,
        ]

    def _line(self) -> str:
        spin = _SPINNER[self.tick % len(_SPINNER)] if self.processed < self.total else _FULL
        columns = self._columns()
        options = self._stat_options()

        # Priority when space runs out: counters > ETA > bar. The counters are
        # the only thing that can tell you the run is writing nothing, which is
        # the failure this whole script has already hit once; the ETA is
        # convenience and the bar is decoration. So take the longest stats that
        # fit and give the bar whatever is left.
        for stats in options:
            if len(stats) + 3 <= columns:
                room = columns - len(stats) - 6
                width = min(self.width, max(0, room))
                if width >= 4:
                    return f"{spin}  {self._bar(width)}  {stats}"
                return f"{spin}  {stats}"

        return f"{spin}  {options[-1][:max(0, columns - 3)]}"

    def _columns(self) -> int:
        if not self.live:
            return 10_000        # not a terminal; nothing to wrap against
        return shutil.get_terminal_size(fallback=(100, 24)).columns

    def advance(self, ok: bool, relevant: bool, has_verdict: bool) -> None:
        with self._lock:
            if ok:
                self.done += 1
            else:
                self.failed += 1
            if relevant:
                self.relevant += 1
            if ok and not has_verdict:
                self.no_verdict += 1
            self.tick += 1
            self._draw()

    def _draw(self) -> None:
        if self.live:
            # \r + clear-to-end: no residue when the line gets shorter.
            self.stream.write("\r\033[K" + self._line())
        elif self.processed % 25 == 0 or self.processed == self.total:
            self.stream.write(self._line() + "\n")
        else:
            return
        self.stream.flush()

    def finish(self) -> None:
        with self._lock:
            self._draw()
            self.stream.write("\n")
            self.stream.flush()


# ─── Preflight ────────────────────────────────────────────────────────────

def prompt_problem(session) -> str | None:
    """Why the stored evaluation prompt can't answer this, or None if it can.

    This exists because it already went wrong: the `listing_evaluation` row in
    the database predated `is_relevant`, so 710 listings were re-evaluated
    against a prompt that never asked the question. Every call succeeded, every
    verdict came back empty, and the credits were gone. Checking the prompt
    costs nothing and is the difference between a typo and a wasted afternoon.
    """
    from dealcourier.db.models import Prompt

    prompt = session.execute(
        select(Prompt).where(Prompt.name == "listing_evaluation")
    ).scalar_one_or_none()

    if prompt is None:
        return "the listing_evaluation prompt is missing from the database"

    schema = prompt.response_schema or {}
    asks = (
        "is_relevant" in (schema.get("properties") or {})
        and "is_relevant" in prompt.user_prompt_template
    )
    if asks:
        return None

    if prompt.customized:
        return (
            "your listing_evaluation prompt was edited in the UI and does not ask\n"
            "  for `is_relevant`, so the model will never return one. Add it to the\n"
            "  prompt and its response schema in the Prompts tab, or reset that\n"
            "  prompt to the shipped default, then re-run."
        )
    return (
        "the stored listing_evaluation prompt predates `is_relevant`.\n"
        "  It should have been refreshed automatically — restart DealCourier once\n"
        "  so the defaults are re-seeded, then re-run."
    )


# ─── Work ─────────────────────────────────────────────────────────────────

def candidates(session, limit=None):
    # Two exclusions, both of which cost real money to get wrong:
    #
    # `evaluated` is also set by the prefilter, which rejects on price without
    # ever calling the model — those carry no relevance signal and re-running
    # them would just hit the prefilter again. Counting them made the estimate
    # ~3x the real one.
    #
    # Orphans (search_item_id NULL, left behind when a hunt is deleted) have no
    # category to be relevant *to*. The model answers anyway, by describing the
    # listing, and every answer is "relevant" — 19 of them, including a monitor,
    # before this was caught.
    query = (
        select(Listing.id)
        .where(
            Listing.evaluated == True,
            Listing.is_relevant.is_(None),
            Listing.search_item_id.is_not(None),
            func.coalesce(Listing.eval_reasoning, "").not_like("Prefiltered%"),
        )
        # Random, not by id: `--limit 20` exists to check the run is working,
        # and the oldest 20 are not representative. The first trial run drew 20
        # consecutive orphans from a long-deleted hunt and looked catastrophic.
        .order_by(func.random())
    )
    if limit:
        query = query.limit(limit)
    return list(session.execute(query).scalars().all())


def _process(listing_id: int, retries: int) -> tuple[bool, bool, bool]:
    """Re-evaluate one listing. Returns (ok, relevant, has_verdict).

    Runs in a worker thread and opens its own sessions — SQLAlchemy sessions
    are not thread-safe, and `evaluate_listing_single` opens its own anyway.

    Retries exist because concurrency is the point of this script: pushing 12+
    requests at a provider makes transient 429s and timeouts likely, and a
    listing lost to one is indistinguishable in the final count from one the
    model genuinely couldn't judge.
    """
    from dealcourier.ai.evaluator import evaluate_listing_single

    for attempt in range(retries + 1):
        # Re-evaluation is gated on `evaluated`, so clear it and let the normal
        # pipeline handle the row — same prompt, same parsing, no second code
        # path that could drift from the real one. Cleared inside the worker so
        # a crash leaves at most `workers` rows re-opened rather than all 917.
        session = get_session()
        try:
            listing = session.get(Listing, listing_id)
            if listing is None:
                return False, False, False
            listing.evaluated = False
            session.commit()
        finally:
            session.close()

        ok = evaluate_listing_single(listing_id)

        session = get_session()
        try:
            listing = session.get(Listing, listing_id)
            verdict = listing.is_relevant if listing is not None else None
        finally:
            session.close()

        if ok:
            return True, verdict is True, verdict is not None

        if attempt < retries:
            time.sleep(2 ** attempt)   # 1s, 2s, 4s...

    return False, False, False


def run_backfill(
    ids: list[int], workers: int, retries: int, stream=sys.stdout, probe: int = 15
) -> tuple[Progress, str]:
    """Re-evaluate `ids` concurrently. Returns (progress, status).

    Status is "completed", "interrupted" or "aborted".

    Results are consumed as they complete rather than in submission order, so
    one slow listing doesn't stall the counter behind it.

    After the first `probe` successful calls, the run aborts if not one of them
    produced a relevance verdict. The preflight catches the known cause, but it
    cannot catch every reason the model might decline to answer, and this is the
    failure mode that actually costs money: calls that succeed, cost credits and
    write nothing. Set probe=0 to disable.
    """
    progress = Progress(len(ids), stream=stream)
    status = "completed"
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="backfill")
    try:
        futures = [pool.submit(_process, i, retries) for i in ids]
        for future in as_completed(futures):
            ok, relevant, has_verdict = future.result()
            progress.advance(ok, relevant, has_verdict)
            if probe and progress.done >= probe and progress.done == progress.no_verdict:
                status = "aborted"
                break
    except KeyboardInterrupt:
        status = "interrupted"
    finally:
        # cancel_futures kills everything not yet started; in-flight calls are
        # already paid for, so let them finish rather than losing their results.
        pool.shutdown(wait=True, cancel_futures=True)
        progress.finish()
    return progress, status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="report only")
    parser.add_argument("--limit", type=int, help="cap how many are processed")
    parser.add_argument(
        "--workers", type=int, default=12,
        help="concurrent evaluations (default 12; lower if failures spike)",
    )
    parser.add_argument(
        "--retries", type=int, default=2,
        help="retries per listing on failure, with backoff (default 2)",
    )
    args = parser.parse_args()

    cfg = load_config()
    init_db(cfg.database_path)

    # Same as application startup: refresh prompts the user hasn't customized.
    # Without this the script runs against whatever prompt happened to be in the
    # database, which is exactly how a whole run got spent on a prompt that
    # predated `is_relevant`.
    seed_default_prompts()

    session = get_session()
    try:
        problem = prompt_problem(session)
        ids = candidates(session, args.limit)
        total_evaluated = session.execute(
            select(func.count(Listing.id)).where(Listing.evaluated == True)
        ).scalar() or 0
        prefiltered = session.execute(
            select(func.count(Listing.id)).where(
                Listing.eval_reasoning.like("Prefiltered%")
            )
        ).scalar() or 0
    finally:
        session.close()

    print(f"evaluated listings         : {total_evaluated}")
    print(f"  of which prefiltered     : {prefiltered}  (skipped — never saw the model)")
    print(f"needing a relevance verdict: {len(ids)}")
    print(f"model                      : {cfg.default_model}")
    print(f"workers                    : {args.workers}")

    if problem:
        print(f"\nRefusing to run — {problem}")
        return 1

    if args.dry_run:
        print("\nDRY RUN — no API calls made, nothing written.")
        print("Prompt check passed: the evaluation prompt does ask for `is_relevant`.")
        print("Run with --limit 20 to measure your real throughput before the full set.")
        return 0
    if not ids:
        print("\nNothing to do.")
        return 0

    # Only once we're committing to a real run: the evaluator logs a line per
    # listing at INFO, so send everything to the log file and leave the terminal
    # to the progress bar. Without this the bar is shredded by 900 log lines.
    logging.basicConfig(
        filename=cfg.log_file, level=logging.INFO, force=True,
        format="%(asctime)s | %(levelname)-7s | %(threadName)-12s | %(message)s",
    )

    print(f"\nRe-evaluating {len(ids)} listings — this spends API credits.")
    print(f"Per-listing logging goes to {cfg.log_file}.\n")

    progress, status = run_backfill(ids, args.workers, args.retries)
    elapsed = time.monotonic() - progress.started
    left = len(ids) - progress.processed

    if status == "aborted":
        print(
            f"\nStopped after {progress.done} listings: not one returned a "
            f"relevance verdict.\nThe calls succeeded and cost credits but wrote "
            f"nothing, so continuing would waste {left} more.\nCheck the "
            f"listing_evaluation prompt and its response schema in the Prompts tab."
        )
        return 1

    if status == "interrupted":
        print(f"\nInterrupted after {_duration(elapsed)}. "
              f"Re-run to pick up the {left} left — "
              f"finished listings are skipped automatically.")

    print(
        f"\nDone in {_duration(elapsed)}. "
        f"{progress.done} re-evaluated, {progress.failed} failed, "
        f"{progress.relevant} judged relevant."
    )
    if progress.no_verdict:
        # Distinct from a failure: the call succeeded, the model just didn't
        # answer the relevance question. Retrying these would not help.
        print(f"{progress.no_verdict} returned no relevance verdict "
              f"(the call worked; the model omitted the field).")
    if progress.failed:
        print(f"Re-run to retry the {progress.failed} that failed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
