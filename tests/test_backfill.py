"""The relevance backfill script.

Worth testing despite being a one-off tool: it spends real API credits on ~900
listings, so a bug that re-evaluates the wrong rows, loses results to a race, or
silently drops failures costs money rather than just time.
"""

import io
import os
import re
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import select

from dealcourier.db.engine import get_session
from dealcourier.db.models import Listing

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import backfill_relevance as bf  # noqa: E402


class FakeTTY(io.StringIO):
    """StringIO that claims to be a terminal, to exercise the live redraw.

    Progress also takes an explicit `live=` because supports_colour's Windows
    branch inspects the process stdout handle, not the stream it is handed, so
    it can't recognise this one.
    """

    def isatty(self):
        return True


def _hunt(session):
    """The search item every test listing belongs to, created on first use."""
    from dealcourier.db.models import SearchItem

    hunt = session.execute(select(SearchItem)).scalars().first()
    if hunt is None:
        hunt = SearchItem(name="Test Hunt", platforms=["tutti"])
        session.add(hunt)
        session.flush()
    return hunt.id


def make_listing(session, **kw):
    """A listing attached to a real search item.

    Attached by default because an orphan can never get a relevance verdict —
    being one is a special case a test has to ask for with
    `search_item_id=None`, not something it falls into by omission.
    """
    if "search_item_id" not in kw:
        kw["search_item_id"] = _hunt(session)
    defaults = dict(
        platform="tutti", platform_id=f"p{kw.get('platform_id', '')}",
        title="thing", price=100, url="https://x.test/1",
        evaluated=True, is_relevant=None, eval_reasoning="Looks like a GPU",
    )
    listing = Listing(**{**defaults, **kw})
    session.add(listing)
    session.flush()
    return listing.id


# ─── Candidate selection ──────────────────────────────────────────────────

def test_prefiltered_listings_are_never_re_evaluated(db):
    """They were rejected on price without the model ever seeing them, so they
    carry no relevance signal — and re-running them just hits the prefilter
    again. Counting them once inflated the estimate from 917 to 2,722."""
    session = get_session()
    try:
        wanted = make_listing(session, platform_id="a")
        make_listing(session, platform_id="b",
                     eval_reasoning="Prefiltered: price 5000 above max_price")
        session.commit()
        assert bf.candidates(session) == [wanted]
    finally:
        session.close()


def test_listings_with_a_verdict_are_skipped(db):
    session = get_session()
    try:
        wanted = make_listing(session, platform_id="a")
        make_listing(session, platform_id="b", is_relevant=True)
        make_listing(session, platform_id="c", is_relevant=False)
        session.commit()
        assert bf.candidates(session) == [wanted]
    finally:
        session.close()


def test_unevaluated_listings_are_skipped(db):
    """Those are the live pipeline's job, not the backfill's."""
    session = get_session()
    try:
        make_listing(session, platform_id="a", evaluated=False)
        session.commit()
        assert bf.candidates(session) == []
    finally:
        session.close()


def test_orphaned_listings_are_skipped(db):
    """A listing whose hunt was deleted has no category to be relevant *to*.
    The model answers anyway — by describing the listing — and says yes every
    time. 19 of those were written, including a monitor, before this was
    caught, so they must never be dispatched at all."""
    session = get_session()
    try:
        wanted = make_listing(session, platform_id="a")
        make_listing(session, platform_id="orphan", search_item_id=None)
        session.commit()
        assert bf.candidates(session) == [wanted]
    finally:
        session.close()


def test_a_limited_run_samples_rather_than_taking_the_oldest(db):
    """`--limit 20` exists to check the run works. Ordering by id made the
    first trial draw 20 consecutive listings from one long-dead hunt, which is
    the least representative sample available."""
    session = get_session()
    try:
        for i in range(60):
            make_listing(session, platform_id=str(i))
        session.commit()

        draws = {tuple(bf.candidates(session, limit=10)) for _ in range(8)}
    finally:
        session.close()
    assert len(draws) > 1, "every --limit run returned the identical slice"


def test_limit_caps_the_slice(db):
    session = get_session()
    try:
        for i in range(5):
            make_listing(session, platform_id=str(i))
        session.commit()
        assert len(bf.candidates(session, limit=2)) == 2
    finally:
        session.close()


# ─── Per-listing processing ───────────────────────────────────────────────

def fake_eval(verdict=True, fail_times=0, sleep=0.0, log=None, lock=None):
    """Stand in for evaluate_listing_single. `fail_times` fails then succeeds."""
    attempts = {}

    def _eval(listing_id):
        if log is not None:
            with lock:
                log.append(("start", listing_id, time.monotonic()))
        if sleep:
            time.sleep(sleep)
        seen = attempts.get(listing_id, 0)
        attempts[listing_id] = seen + 1
        if seen < fail_times:
            return False
        session = get_session()
        try:
            listing = session.get(Listing, listing_id)
            listing.evaluated = True
            listing.is_relevant = verdict
            session.commit()
        finally:
            session.close()
        return True

    return _eval


def test_a_transient_failure_is_retried(db):
    """Concurrency makes 429s and timeouts likely; a listing lost to one would
    otherwise be indistinguishable from one the model couldn't judge."""
    session = get_session()
    try:
        listing_id = make_listing(session, platform_id="a")
        session.commit()
    finally:
        session.close()

    with patch("dealcourier.ai.evaluator.evaluate_listing_single",
               fake_eval(fail_times=2)), \
         patch.object(bf.time, "sleep", lambda s: None):
        ok, relevant, has_verdict = bf._process(listing_id, retries=2)

    assert (ok, relevant, has_verdict) == (True, True, True)


def test_giving_up_after_the_retries_is_reported_not_swallowed(db):
    session = get_session()
    try:
        listing_id = make_listing(session, platform_id="a")
        session.commit()
    finally:
        session.close()

    with patch("dealcourier.ai.evaluator.evaluate_listing_single",
               fake_eval(fail_times=99)), \
         patch.object(bf.time, "sleep", lambda s: None):
        ok, _, _ = bf._process(listing_id, retries=2)

    assert ok is False


def test_a_missing_listing_does_not_crash_the_worker(db):
    """One bad id must not take down a run that has already spent credits."""
    assert bf._process(999999, retries=1) == (False, False, False)


# ─── The parallel driver ──────────────────────────────────────────────────

def test_listings_are_processed_concurrently(db):
    """The whole point of the change: 917 listings at ~30s each is 8 hours
    serially, and almost all of that is waiting on the provider."""
    session = get_session()
    try:
        ids = [make_listing(session, platform_id=str(i)) for i in range(12)]
        session.commit()
    finally:
        session.close()

    lock = threading.Lock()
    active, peak = [], [0]

    def tracking_eval(listing_id):
        with lock:
            active.append(listing_id)
            peak[0] = max(peak[0], len(active))
        time.sleep(0.15)
        session = get_session()
        try:
            listing = session.get(Listing, listing_id)
            listing.evaluated = True
            listing.is_relevant = True
            session.commit()
        finally:
            session.close()
        with lock:
            active.remove(listing_id)
        return True

    started = time.monotonic()
    with patch("dealcourier.ai.evaluator.evaluate_listing_single", tracking_eval):
        progress, status = bf.run_backfill(
            ids, workers=6, retries=0, stream=FakeTTY())
    elapsed = time.monotonic() - started

    assert peak[0] >= 5, f"peak concurrency was only {peak[0]}"
    assert progress.done == 12 and progress.failed == 0
    assert status == "completed"
    # Serial would be 12 x 0.15 = 1.8s; six at a time should be well under.
    assert elapsed < 1.2, f"took {elapsed:.2f}s — did it actually parallelise?"


def test_every_listing_gets_its_verdict_written(db):
    session = get_session()
    try:
        ids = [make_listing(session, platform_id=str(i)) for i in range(10)]
        session.commit()
    finally:
        session.close()

    with patch("dealcourier.ai.evaluator.evaluate_listing_single",
               fake_eval(verdict=True)):
        progress, _ = bf.run_backfill(ids, workers=4, retries=0, stream=FakeTTY())

    assert (progress.done, progress.relevant) == (10, 10)

    session = get_session()
    try:
        rows = session.execute(select(Listing)).scalars().all()
    finally:
        session.close()
    assert all(r.is_relevant is True and r.evaluated for r in rows)
    # Nothing left half-open: a crashed run must not strand `evaluated = 0`.
    assert bf.candidates(get_session()) == []


def test_counters_survive_concurrent_updates(db):
    """`advance` is called from the main thread, but the counters are read for
    the final report — an off-by-N here would misreport spend."""
    progress = bf.Progress(200, stream=FakeTTY())
    threads = [
        threading.Thread(target=lambda: [
            progress.advance(True, True, True) for _ in range(50)
        ])
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert progress.done == 200
    assert progress.relevant == 200
    assert progress.processed == 200


# ─── Preflight: the prompt must actually ask the question ─────────────────
# All three tests below exist because of one incident: 710 listings were
# re-evaluated against a `listing_evaluation` prompt that predated
# `is_relevant`. Every call succeeded, every verdict was empty, and the visible
# counters looked healthy the whole way.

def store_prompt(session, *, asks: bool, customized: bool = False):
    from dealcourier.db.models import Prompt

    properties = {"estimated_value": {"type": "integer"}}
    template = "Title: {{ title }}\nReturn estimated_value."
    if asks:
        properties["is_relevant"] = {"type": "boolean"}
        template += "\nAlso return is_relevant."
    session.add(Prompt(
        name="listing_evaluation", system_prompt="s",
        user_prompt_template=template,
        response_schema={"type": "object", "properties": properties},
        customized=customized,
    ))
    session.commit()


def test_a_prompt_without_is_relevant_is_refused(db):
    session = get_session()
    try:
        store_prompt(session, asks=False)
        problem = bf.prompt_problem(session)
    finally:
        session.close()
    assert problem is not None and "predates" in problem


def test_a_customized_prompt_gets_different_advice(db):
    """Re-seeding won't fix a prompt the user edited, so telling them to
    restart would send them in a circle."""
    session = get_session()
    try:
        store_prompt(session, asks=False, customized=True)
        problem = bf.prompt_problem(session)
    finally:
        session.close()
    assert problem is not None and "Prompts tab" in problem
    assert "restart" not in problem


def test_a_prompt_that_asks_is_accepted(db):
    session = get_session()
    try:
        store_prompt(session, asks=True)
        assert bf.prompt_problem(session) is None
    finally:
        session.close()


def test_a_missing_prompt_is_refused(db):
    session = get_session()
    try:
        assert "missing" in bf.prompt_problem(session)
    finally:
        session.close()


# ─── Circuit breaker ──────────────────────────────────────────────────────

def test_a_run_producing_no_verdicts_aborts_early(db):
    """The preflight catches the known cause; this catches the rest. Calls that
    succeed, cost credits and write nothing are the expensive failure mode."""
    session = get_session()
    try:
        ids = [make_listing(session, platform_id=str(i)) for i in range(200)]
        session.commit()
    finally:
        session.close()

    def eval_without_verdict(listing_id):
        session = get_session()
        try:
            listing = session.get(Listing, listing_id)
            listing.evaluated = True
            listing.estimated_value = 500      # the call "worked"...
            session.commit()                   # ...but is_relevant stays NULL
        finally:
            session.close()
        return True

    with patch("dealcourier.ai.evaluator.evaluate_listing_single",
               eval_without_verdict):
        progress, status = bf.run_backfill(
            ids, workers=4, retries=0, stream=FakeTTY(), probe=15)

    assert status == "aborted"
    assert progress.done == progress.no_verdict
    # Stopped near the probe rather than burning all 200. In-flight calls are
    # already paid for, so a little overshoot past the probe is expected.
    assert progress.done < 40, f"burned {progress.done} before noticing"


def test_a_healthy_run_is_not_aborted(db):
    """The breaker must not fire when verdicts are coming back."""
    session = get_session()
    try:
        ids = [make_listing(session, platform_id=str(i)) for i in range(40)]
        session.commit()
    finally:
        session.close()

    with patch("dealcourier.ai.evaluator.evaluate_listing_single",
               fake_eval(verdict=False)):
        progress, status = bf.run_backfill(
            ids, workers=4, retries=0, stream=FakeTTY(), probe=15)

    # is_relevant=False is a real verdict — "wrong product" is an answer.
    assert status == "completed"
    assert progress.done == 40 and progress.no_verdict == 0


# ─── Progress rendering ───────────────────────────────────────────────────

def test_no_verdict_is_visible_while_the_run_is_going(db):
    """It was only in the final summary, so a run writing nothing looked
    healthy for 710 listings."""
    progress = bf.Progress(100, stream=FakeTTY(), live=True)
    progress.advance(ok=True, relevant=False, has_verdict=False)
    assert "no verdict 1" in progress._stat_options()[0]


def rendered(progress, columns, monkeypatch):
    import shutil as _shutil
    monkeypatch.setattr(
        _shutil, "get_terminal_size",
        lambda fallback=None: os.terminal_size((columns, 24)))
    return re.sub(r"\033\[[0-9;]*m", "", progress._line())


def busy_progress():
    progress = bf.Progress(925, stream=FakeTTY(), live=True)
    progress.done, progress.relevant, progress.no_verdict = 710, 240, 3
    progress.started = time.monotonic() - 600     # so a rate and ETA exist
    return progress


@pytest.mark.parametrize("columns", [200, 120, 100, 80, 60, 40, 20])
def test_the_line_never_exceeds_the_terminal_width(columns, monkeypatch):
    """A wrapped line breaks \\r redraw and leaves the terminal scrolling
    garbage — which is how an ETA ended up cut off mid-word during a real run."""
    line = rendered(busy_progress(), columns, monkeypatch)
    assert len(line) <= columns, f"{len(line)} chars at {columns}: {line!r}"
    assert "710/925" in line          # progress itself always survives


def test_a_wide_terminal_shows_everything(monkeypatch):
    line = rendered(busy_progress(), 120, monkeypatch)
    assert "no verdict 3" in line and "ETA" in line and "/min" in line
    assert bf._TRACK in line          # and still has room for the bar


def test_the_counters_outrank_the_eta_when_space_is_tight(monkeypatch):
    """The counters are the only thing that can tell you a run is writing
    nothing — the failure this script has already hit once. The ETA is
    convenience, so it goes first."""
    line = rendered(busy_progress(), 80, monkeypatch)
    assert "no verdict 3" in line
    assert "ETA" not in line


def test_rate_and_eta_are_withheld_until_they_mean_something():
    """Two listings into a run the extrapolated rate is noise — it read
    12,909,106,463/min in one test. Say nothing rather than something wrong."""
    progress = bf.Progress(925, stream=FakeTTY(), live=True)
    progress.done = 2
    assert "/min" not in progress._stat_options()[0]
    assert "ETA" not in progress._stat_options()[0]


def test_the_track_is_a_distinct_glyph_not_just_dim():
    """Dim alone vanishes when the line is copied or logged, making a 1%-done
    bar read as finished."""
    progress = bf.Progress(100, width=30, stream=FakeTTY(), live=True)
    progress.done = 1
    bar = re.sub(r"\033\[[0-9;]*m", "", progress._bar(30))
    assert bf._TRACK in bar
    assert bar.count(bf._FULL) == 0      # nothing solid at 1%
    assert len(bar) == 30

def test_bar_uses_half_cells_for_double_resolution():
    """Braille's two dot columns per cell are the reason to use it here: a
    30-cell bar moves in 60 steps, so it isn't frozen for minutes at a time."""
    progress = bf.Progress(120, width=30, stream=FakeTTY(), live=True)
    progress.done = 2       # 2/120 of 60 half-cells = exactly 1
    bar = progress._bar(30)
    assert bf._HALF in bar
    assert bar.count(bf._TRACK) == 29    # 0 filled + 29 track


def test_bar_is_full_at_completion():
    progress = bf.Progress(10, width=30, stream=FakeTTY(), live=True)
    progress.done = 10
    bar = progress._bar(30)
    assert bar.count(bf._FULL) == 30 and bf._HALF not in bar


def test_no_escape_codes_when_output_is_piped():
    """Redirecting to a file must not produce megabytes of escape sequences."""
    plain = io.StringIO()          # isatty() is False
    progress = bf.Progress(50, stream=plain)
    for _ in range(50):
        progress.advance(True, False, True)
    progress.finish()

    text = plain.getvalue()
    assert "\033" not in text and "\r" not in text
    # Periodic lines, not one per listing.
    assert 0 < text.count("\n") <= 5


def test_live_output_redraws_one_line():
    tty = FakeTTY()
    progress = bf.Progress(50, stream=tty, live=True)
    for _ in range(10):
        progress.advance(True, False, True)

    text = tty.getvalue()
    assert text.count("\r") == 10
    assert "\033[K" in text          # clear-to-end, so no stale residue
    assert text.count("\n") == 0     # nothing scrolls until finish()


@pytest.mark.parametrize("seconds,expected", [
    (45, "45s"), (90, "1m 30s"), (3600, "1h 00m"), (4500, "1h 15m"),
])
def test_duration_formatting(seconds, expected):
    assert bf._duration(seconds) == expected
