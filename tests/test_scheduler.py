"""Scheduler lifecycle: does it actually run, and can you steer it.

The headline test here is `test_the_schedule_actually_fires_after_start`. The
job used to be created with `next_run_time=None`, which in APScheduler means
"paused", not "skip the first fire" — so after every restart nothing ran until
something called reschedule_job. Setting the interval from the UI did exactly
that, which is why the schedule appeared to depend on poking it after a restart,
and why it looked like the interval couldn't be changed.
"""

import time
from unittest.mock import patch

import pytest
from sqlalchemy import select

from dealcourier.db.engine import get_session
from dealcourier.db.models import ScrapeRun, SearchItem
from dealcourier.timeutil import utc_now


@pytest.fixture()
def scheduler(db):
    """A started scheduler with the scrape cycle stubbed out."""
    import dealcourier.scheduler.runner as runner

    fired = []
    with patch.object(runner, "run_scrape_cycle", lambda: fired.append(utc_now())):
        runner.start_scheduler()
        try:
            yield runner, fired
        finally:
            runner.stop_scheduler()
            runner._scheduler = None


def test_the_schedule_actually_fires_after_start(db):
    """A fresh scheduler must run on its own. It did not: the job was created
    paused, so a restart silently stopped all scraping until someone touched
    the interval."""
    import dealcourier.scheduler.runner as runner

    fired = []
    with patch.object(runner, "run_scrape_cycle", lambda: fired.append(1)):
        runner.start_scheduler()
        try:
            # Compress the interval; the point is that it fires unprompted.
            runner.get_scheduler().reschedule_job(
                "scrape_cycle", trigger="interval", seconds=1)
            time.sleep(2.5)
        finally:
            runner.stop_scheduler()
            runner._scheduler = None

    assert fired, "the scrape job never fired — is it paused again?"


def test_the_first_run_is_not_immediate(scheduler):
    """The original intent behind next_run_time=None: booting the app should
    not kick off a 30-minute ricardo scrape straight away."""
    runner, fired = scheduler
    time.sleep(0.5)
    assert fired == []
    job = runner.get_scheduler().get_job("scrape_cycle")
    assert job.next_run_time is not None


def test_the_interval_can_be_changed_repeatedly(scheduler):
    """The reported symptom. Each change must stick and be readable back."""
    runner, _ = scheduler
    for minutes in (30, 45, 15, 90):
        assert runner.update_scrape_interval(minutes) == minutes
        assert runner.current_interval_minutes() == minutes


def test_the_reported_interval_comes_from_the_live_trigger(scheduler):
    """The persisted setting and the running scheduler disagreed for half a day
    once, and the UI had no way to tell. Status reads the trigger."""
    from dealcourier import settings as app_settings

    runner, _ = scheduler
    runner.update_scrape_interval(45)
    app_settings.set_scrape_interval(30)      # make them disagree on purpose

    assert runner.get_scheduler_status()["interval_minutes"] == 45


def test_a_rejected_interval_does_not_change_anything(scheduler):
    runner, _ = scheduler
    runner.update_scrape_interval(30)
    with pytest.raises(ValueError):
        runner.update_scrape_interval(0)
    assert runner.current_interval_minutes() == 30


def test_pausing_stops_the_schedule_and_is_reported(scheduler):
    runner, fired = scheduler
    runner.set_paused(True)

    status = runner.get_scheduler_status()
    assert status["paused"] is True
    assert status["next_run"] is None

    runner.get_scheduler().reschedule_job("scrape_cycle", trigger="interval", seconds=1)
    runner.set_paused(True)      # reschedule un-pauses, so pause again
    time.sleep(1.5)
    assert fired == []


def test_resuming_restores_the_schedule(scheduler):
    runner, _ = scheduler
    runner.set_paused(True)
    runner.set_paused(False)

    status = runner.get_scheduler_status()
    assert status["paused"] is False
    assert status["next_run"] is not None


def test_a_paused_schedule_survives_a_restart(db):
    """A pause that silently lifted on reboot would be worse than no pause."""
    import dealcourier.scheduler.runner as runner

    with patch.object(runner, "run_scrape_cycle", lambda: None):
        runner.start_scheduler()
        runner.set_paused(True)
        runner.stop_scheduler()
        runner._scheduler = None

        runner.start_scheduler()
        try:
            assert runner.get_scheduler_status()["paused"] is True
        finally:
            runner.stop_scheduler()
            runner._scheduler = None


# ─── Stale runs ───────────────────────────────────────────────────────────

def test_runs_left_running_by_a_dead_process_are_closed(db):
    """Nothing else ever clears them: the row is only finalised at the end of
    the cycle, so a crash during a 30-minute scrape strands it as `running`
    forever, at the top of the table and counted as in-flight."""
    from dealcourier.scheduler.runner import reap_stale_runs

    session = get_session()
    try:
        item = SearchItem(name="x", created_at=utc_now(), updated_at=utc_now())
        session.add(item)
        session.commit()
        session.add(ScrapeRun(search_item_id=item.id, status="running",
                              started_at=utc_now()))
        session.add(ScrapeRun(search_item_id=item.id, status="completed",
                              started_at=utc_now(), finished_at=utc_now()))
        session.commit()
    finally:
        session.close()

    assert reap_stale_runs() == 1

    session = get_session()
    try:
        statuses = sorted(
            r.status for r in session.execute(select(ScrapeRun)).scalars()
        )
        interrupted = session.execute(
            select(ScrapeRun).where(ScrapeRun.status == "interrupted")
        ).scalar_one()
    finally:
        session.close()

    assert statuses == ["completed", "interrupted"]
    assert interrupted.finished_at is not None
    assert "stopped mid-run" in interrupted.error_message


def test_reaping_is_safe_when_nothing_is_stale(db):
    from dealcourier.scheduler.runner import reap_stale_runs
    assert reap_stale_runs() == 0


# ─── Settings persistence ─────────────────────────────────────────────────

def test_a_failed_setting_write_is_not_swallowed(db):
    """It used to log and return, so a write lost to SQLite contention looked
    exactly like a successful one all the way up to the API."""
    from dealcourier import settings as app_settings

    with patch("dealcourier.settings.get_session", side_effect=RuntimeError("locked")):
        with pytest.raises(RuntimeError):
            app_settings.set_scrape_interval(42)


# ─── Timezone ─────────────────────────────────────────────────────────────

def test_the_first_run_is_scheduled_ahead_not_behind(db):
    """APScheduler reads a naive datetime as local time, so the project's
    naive-UTC utc_now() lands hours in the PAST east of Greenwich and the
    "delayed" first run fires instantly. Caught exactly that way."""
    import dealcourier.scheduler.runner as runner
    from datetime import datetime

    with patch.object(runner, "run_scrape_cycle", lambda: None):
        runner.start_scheduler()
        try:
            job = runner.get_scheduler().get_job("scrape_cycle")
            assert job.next_run_time > datetime.now(job.next_run_time.tzinfo)
        finally:
            runner.stop_scheduler()
            runner._scheduler = None


def test_the_countdown_is_positive_and_close_to_the_interval(db):
    import dealcourier.scheduler.runner as runner

    with patch.object(runner, "run_scrape_cycle", lambda: None):
        runner.start_scheduler()
        try:
            runner.update_scrape_interval(30)
            seconds = runner.get_scheduler_status()["next_run_in_seconds"]
        finally:
            runner.stop_scheduler()
            runner._scheduler = None

    # A negative or absurd countdown is how the timezone bug shows in the UI.
    assert 0 < seconds <= 30 * 60


# ─── Live progress ────────────────────────────────────────────────────────

def test_progress_is_empty_when_nothing_is_running():
    from dealcourier.scheduler import progress
    progress.finish_cycle()
    assert progress.snapshot() is None


def test_progress_weights_platforms_by_term_count():
    """Averaging the platforms' percentages would call it half done when tutti
    has finished its 61 terms and ricardo is 5 into 37 -- but ricardo is where
    all the remaining wall-clock is."""
    from dealcourier.scheduler import progress

    progress.start_cycle(["Portable AC units"])
    progress.start_platform("tutti", 61)
    progress.start_platform("ricardo", 37)
    for _ in range(61):
        progress.advance("tutti", found=3, new=1)
    progress.finish_platform("tutti")
    for _ in range(5):
        progress.advance("ricardo", found=2, new=0)

    snap = progress.snapshot()
    try:
        assert snap["terms_done"] == 66 and snap["terms_total"] == 98
        assert snap["fraction"] == pytest.approx(66 / 98, abs=1e-3)
        assert snap["found"] == 61 * 3 + 5 * 2
        assert snap["new"] == 61
        by_platform = {p["platform"]: p for p in snap["platforms"]}
        assert by_platform["tutti"]["finished"] is True
        assert by_platform["ricardo"]["finished"] is False
    finally:
        progress.finish_cycle()


def test_progress_survives_updates_for_an_unknown_platform():
    """The runner can report a term after the run was cleared -- a late thread
    must not raise into the scrape loop."""
    from dealcourier.scheduler import progress

    progress.finish_cycle()
    progress.advance("tutti", 1, 1)         # no active run
    progress.finish_platform("tutti")

    progress.start_cycle(["x"])
    try:
        progress.advance("never-started", 1, 1)
        assert progress.snapshot()["terms_total"] == 0
    finally:
        progress.finish_cycle()


def test_progress_is_cleared_between_cycles():
    """A finished cycle must not leave its marketplace bars on screen for the
    next one."""
    from dealcourier.scheduler import progress

    progress.start_cycle(["first"])
    progress.start_platform("tutti", 10)
    progress.advance("tutti", 1, 1)
    progress.start_cycle(["second"])
    try:
        snap = progress.snapshot()
        assert snap["hunts"] == ["second"]
        assert snap["platforms"] == []
    finally:
        progress.finish_cycle()


def test_progress_names_every_hunt_in_flight():
    """Marketplace workers are shared, so several hunts run at once and there
    is no single "current" one to name."""
    from dealcourier.scheduler import progress

    progress.start_cycle(["Portable AC units", "Sewing machines"])
    try:
        snap = progress.snapshot()
        assert snap["hunts"] == ["Portable AC units", "Sewing machines"]
    finally:
        progress.finish_cycle()
