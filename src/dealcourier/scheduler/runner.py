"""APScheduler-based job runner for scrape/evaluate cycles."""

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import func, select

from dealcourier import settings as app_settings
from dealcourier.ai.generation import generate_search_terms, get_term_pool
from dealcourier.config import get_config
from dealcourier.db.engine import get_session
from dealcourier.db.models import Listing, ScrapeRun, ScrapeRunPlatform, SearchItem
from dealcourier.distance import distance_km
from dealcourier.notifications.discord import send_notifications_for_passed
from dealcourier.scheduler import eval_queue, progress, term_scoring
from dealcourier.scrapers.anibis import AnibisScraper
from dealcourier.scrapers.base import BaseScraper
from dealcourier.scrapers.ricardo import RicardoScraper
from dealcourier.scrapers.tutti import TuttiScraper
from dealcourier.timeutil import utc_now

logger = logging.getLogger("dealcourier.scheduler")

_scheduler: BackgroundScheduler | None = None

SCRAPERS: dict[str, type[BaseScraper]] = {
    "tutti": TuttiScraper,
    "ricardo": RicardoScraper,
    "anibis": AnibisScraper,
}


def get_scheduler() -> BackgroundScheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = BackgroundScheduler()
    return _scheduler


def start_scheduler() -> None:
    """Start the scheduler with default jobs.

    Prefers a persisted scrape interval (set via the UI) over the config default,
    so restarts keep the user's chosen cadence.
    """
    cfg = get_config()
    scheduler = get_scheduler()

    persisted = app_settings.get_scrape_interval()
    scrape_minutes = persisted if persisted is not None else cfg.scrape_interval_minutes
    source = "persisted" if persisted is not None else "config"

    reap_stale_runs()

    scheduler.add_job(
        run_scrape_cycle,
        "interval",
        minutes=scrape_minutes,
        id="scrape_cycle",
        replace_existing=True,
        # One interval out, so the first cycle doesn't fire the instant the app
        # boots. Passing next_run_time=None here does NOT mean that -- it means
        # "create the job paused", so the scrape then never ran at all until
        # something called reschedule_job. Setting the interval from the UI did
        # exactly that, which is why the schedule appeared to depend on poking
        # it after every restart.
        #
        # Timezone-aware local time, NOT the project's naive-UTC utc_now():
        # APScheduler reads a naive datetime as local, so a naive UTC value
        # lands hours in the past east of Greenwich and fires immediately.
        next_run_time=datetime.now().astimezone() + timedelta(minutes=scrape_minutes),
        misfire_grace_time=300,  # Still fire if up to 5 min late
    )

    scheduler.start()

    if app_settings.get_schedule_paused():
        scheduler.get_job("scrape_cycle").pause()
        logger.info(
            f"Scheduler started PAUSED (interval {scrape_minutes}m from {source}). "
            f"Resume it from the Schedule tab."
        )
        return

    logger.info(
        f"Scheduler started. Scrape interval: {scrape_minutes}m ({source}), "
        f"first run at {scheduler.get_job('scrape_cycle').next_run_time:%H:%M}"
    )


def reap_stale_runs() -> int:
    """Close scrape runs left `running` by a process that died mid-cycle.

    Nothing else ever clears them: the row is only finalised at the end of
    run_scrape_cycle, so a crash or a restart during a 30-minute ricardo scrape
    strands it as `running` forever. They then sit at the top of the runs table
    and count as in-flight in every summary.
    """
    session = get_session()
    try:
        stale = session.execute(
            select(ScrapeRun).where(ScrapeRun.status == "running")
        ).scalars().all()
        for run in stale:
            run.status = "interrupted"
            run.finished_at = run.finished_at or utc_now()
            run.error_message = run.error_message or "Process stopped mid-run"
        session.commit()
        if stale:
            logger.info(f"Marked {len(stale)} interrupted run(s) from a previous process")
        return len(stale)
    except Exception as e:
        session.rollback()
        logger.error(f"Could not reap stale runs: {e}")
        return 0
    finally:
        session.close()


def set_paused(paused: bool) -> bool:
    """Pause or resume the scrape schedule. Returns the resulting paused state.

    A real control, rather than the interval-poke that was accidentally serving
    as one. Persisted so it survives a restart -- a paused scheduler that
    silently resumes on reboot would be worse than no pause button.
    """
    scheduler = get_scheduler()
    job = scheduler.get_job("scrape_cycle")
    if job is None:
        return False
    if paused:
        job.pause()
    else:
        job.resume()
    app_settings.set_schedule_paused(paused)
    logger.info(f"Scrape schedule {'paused' if paused else 'resumed'}")
    return paused


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("Scheduler stopped")


def current_interval_minutes() -> int:
    """The interval the scheduler is actually running at.

    Read from the live trigger, not from the setting: those disagreed for half a
    day once and the UI had no way to tell. The persisted value is only the
    fallback for when no job exists yet.
    """
    job = get_scheduler().get_job("scrape_cycle")
    interval = getattr(getattr(job, "trigger", None), "interval", None)
    if interval is not None:
        return max(1, round(interval.total_seconds() / 60))
    persisted = app_settings.get_scrape_interval()
    return persisted if persisted is not None else get_config().scrape_interval_minutes


def get_scheduler_status() -> dict:
    """Everything the Schedule tab needs to say what the scheduler is doing."""
    from dealcourier.scheduler import progress

    scheduler = get_scheduler()
    job = scheduler.get_job("scrape_cycle")
    next_run = job.next_run_time if job else None
    # APScheduler represents "paused" as a job with no next fire time, so this
    # is the same condition the bug produced -- but now it can only happen
    # because the user asked for it.
    paused = job is not None and next_run is None

    seconds_until = None
    if next_run is not None:
        # Compared against aware local time. next_run carries APScheduler's own
        # timezone, so tagging naive UTC with it would be off by the offset.
        seconds_until = max(
            0, round((next_run - datetime.now(next_run.tzinfo)).total_seconds())
        )

    return {
        "running": scheduler.running,
        "paused": paused,
        "interval_minutes": current_interval_minutes(),
        "next_run": next_run.isoformat() if next_run else None,
        "next_run_in_seconds": seconds_until,
        "active_run": progress.snapshot(),
        "queued_evaluations": eval_queue.pending(),
    }


def update_scrape_interval(minutes: int) -> int:
    """Update the scrape interval and persist it across restarts.

    Returns the interval the scheduler ended up on, read back from the live
    trigger. Raises if either half fails, so the API can report a real failure
    instead of always answering "updated" -- the persist step used to swallow
    its own errors, making a lost setting indistinguishable from a saved one.
    """
    if minutes < 1:
        raise ValueError("Interval must be at least 1 minute")

    scheduler = get_scheduler()
    if scheduler.get_job("scrape_cycle") is None:
        raise RuntimeError("Scheduler is not running")

    scheduler.reschedule_job("scrape_cycle", trigger="interval", minutes=minutes)
    app_settings.set_scrape_interval(minutes)

    applied = current_interval_minutes()
    logger.info(f"Scrape interval updated to {applied} minutes (persisted)")
    return applied


def trigger_scrape_now() -> None:
    """Trigger an immediate scrape run (runs in scheduler thread)."""
    scheduler = get_scheduler()
    scheduler.add_job(
        run_scrape_cycle,
        id="manual_scrape",
        replace_existing=True,
    )
    logger.info("Manual scrape triggered")


def run_scrape_cycle() -> None:
    """Execute one full scrape -> evaluate -> filter -> notify cycle."""
    cfg = get_config()
    logger.info("=== Starting scrape cycle ===")

    session = get_session()
    try:
        search_items = session.execute(
            select(SearchItem).where(SearchItem.enabled == True)
        ).scalars().all()

        if not search_items:
            logger.info("No enabled search items. Skipping cycle.")
            return

        cycle_new = cycle_evaluated = cycle_passed = cycle_sent = 0

        # Each search item gets its own ScrapeRun covering the whole
        # scrape -> evaluate -> notify pipeline, so the run row can record what
        # actually happened to *its* listings. Evaluating one combined batch
        # after the loop would leave every run's counters at zero, since there
        # would be no run to attribute the results to.
        for search_item in search_items:
            run = ScrapeRun(
                search_item_id=search_item.id,
                started_at=utc_now(),
            )
            session.add(run)
            session.commit()
            progress.start_run(search_item.name)

            try:
                # _scrape_search_item submits each platform's listings to the
                # evaluation queue as soon as they're inserted, so the AI works
                # through platform A while platform B is still being scraped.
                new_ids, platform_results = _scrape_search_item(
                    session, search_item, run
                )
                session.commit()

                if new_ids:
                    remaining = eval_queue.pending()
                    logger.info(
                        f"Scraping done for '{search_item.name}'; waiting on "
                        f"{remaining} queued evaluation(s)"
                    )
                    eval_queue.wait_idle()
                    run.listings_evaluated = _count_evaluated(session, new_ids)
                    run.listings_passed = _count_passed(session, new_ids)
                    # Workers already notify the moment a listing passes. This
                    # is a backstop for anything that slipped through (a worker
                    # dying between evaluating and notifying) and is normally a
                    # no-op, since send_notifications_for_passed skips listings
                    # already marked notified. Safe to run: wait_idle() has
                    # returned, so no worker can be racing it.
                    late = send_notifications_for_passed(new_ids)
                    if late:
                        logger.warning(f"{late} notification(s) sent late by the backstop")
                    run.notifications_sent = _count_notified(session, new_ids)

                # After wait_idle(), so is_relevant is populated. Every queried
                # term is scored, including the ones that came back empty.
                _record_term_observations(session, search_item.id, platform_results)
                _record_platform_stats(session, run, platform_results)

                run.finished_at = utc_now()
                run.status = "completed"
                session.commit()

                cycle_new += len(new_ids)
                cycle_evaluated += run.listings_evaluated
                cycle_passed += run.listings_passed
                cycle_sent += run.notifications_sent
            except Exception as e:
                run.finished_at = utc_now()
                run.status = "failed"
                run.error_message = str(e)
                session.commit()
                logger.error(f"Scrape failed for '{search_item.name}': {e}")
            finally:
                # Cleared per item, not per cycle: with several hunts the next
                # one starts immediately, and leaving the previous item's
                # progress up would misreport which one is running.
                progress.finish_run()

        if cycle_new:
            logger.info(
                f"Cycle complete: {cycle_new} new, {cycle_evaluated} evaluated, "
                f"{cycle_passed} passed, {cycle_sent} notified"
            )
        else:
            logger.info("No new listings found this cycle")

    except Exception as e:
        logger.error(f"Scrape cycle failed: {e}")
    finally:
        session.close()

    logger.info("=== Scrape cycle finished ===")


def _count_where(session, listing_ids: list[int], *conditions) -> int:
    """Count listings among `listing_ids` matching `conditions`.

    The evaluation workers run in their own sessions and threads, so results
    have to be read back from the database. The commit first drops this
    session's read snapshot -- without it we'd count against state from before
    the workers ran and get zeroes.
    """
    if not listing_ids:
        return 0
    session.commit()
    return session.execute(
        select(func.count(Listing.id)).where(
            Listing.id.in_(listing_ids), *conditions
        )
    ).scalar() or 0


def _count_evaluated(session, listing_ids: list[int]) -> int:
    return _count_where(session, listing_ids, Listing.evaluated == True)


def _count_passed(session, listing_ids: list[int]) -> int:
    return _count_where(session, listing_ids, Listing.passed_filters == True)


def _count_notified(session, listing_ids: list[int]) -> int:
    """Counted from the DB, not from a return value: notifications are now sent
    by the workers as they go, so no single call knows the total."""
    return _count_where(session, listing_ids, Listing.notified == True)


@dataclass
class TermRecord:
    """What one search term did on one platform in one run."""

    term: str
    listing_ids: list[int] = field(default_factory=list)
    seconds: float = 0.0


@dataclass
class PlatformResult:
    platform: str
    found: int = 0
    new_ids: list[int] = field(default_factory=list)
    term_records: list[TermRecord] = field(default_factory=list)
    terms_queried: int = 0
    terms_available: int = 0
    seconds: float = 0.0
    error: str | None = None


def _term_budget(session, search_item_id: int, platform: str,
                 pool_size: int, cfg) -> int:
    """How many terms this platform can query within its time budget.

    Derived from measured request time plus the configured delay rather than a
    fixed number, so ricardo's 30s delay produces ~40 terms where tutti's 2s
    produces the whole pool, without either being hand-tuned.
    """
    hard_cap = getattr(cfg, f"{platform}_max_terms", 0) or 0
    budget_minutes = getattr(cfg, "platform_time_budget_minutes", 0.0) or 0.0

    if budget_minutes <= 0:
        count = pool_size
    else:
        delay = getattr(cfg, f"{platform}_delay_seconds", 1.0) or 0.0
        request = term_scoring.measured_request_seconds(
            session, search_item_id, platform, fallback=2.0
        )
        count = max(1, int((budget_minutes * 60) // (delay + request)))

    if hard_cap > 0:
        count = min(count, hard_cap)
    return min(count, pool_size)


def _store_listings(session, search_item_id: int, raw_listings, seen: set) -> list[int]:
    """Insert the not-yet-known listings and return their new IDs."""
    new_ids: list[int] = []
    for raw in raw_listings:
        if raw.platform_id in seen:
            continue
        seen.add(raw.platform_id)  # guards duplicates within this batch too

        listing = Listing(
            platform=raw.platform,
            platform_id=raw.platform_id,
            search_item_id=search_item_id,
            title=raw.title,
            description=raw.description,
            category=raw.category,
            price=raw.price,
            currency=raw.currency,
            url=raw.url,
            image_url=raw.image_url,
            search_term=raw.search_term,
            seller_name=raw.seller_name,
            postcode=raw.postcode,
            location=raw.location,
            shipping_cost=raw.shipping_cost,
            distance_km=distance_km(raw.postcode, raw.location),
            listed_at=raw.listed_at,
            auction_end_at=raw.auction_end_at,
            has_buy_now=raw.has_buy_now,
            scraped_at=utc_now(),
        )
        session.add(listing)
        session.flush()  # Get the ID
        new_ids.append(listing.id)

    session.commit()
    return new_ids


def _scrape_platform(
    search_item_id: int, item_name: str, platform_name: str, pool: list[str], cfg
) -> PlatformResult:
    """Scrape one platform end to end. Runs in its own thread and session.

    Opens its own session on purpose: SQLAlchemy sessions are not thread-safe,
    so sharing the caller's would corrupt state as soon as two platforms are
    scraped concurrently.
    """
    result = PlatformResult(platform=platform_name, terms_available=len(pool))
    scraper_cls = SCRAPERS.get(platform_name)
    if scraper_cls is None:
        logger.warning(f"Unknown platform: {platform_name}")
        result.error = "Unknown platform"
        return result

    started = time.monotonic()
    session = get_session()
    try:
        stats = term_scoring.get_stats(session, search_item_id, platform_name)
        budget = _term_budget(session, search_item_id, platform_name, len(pool), cfg)
        terms = term_scoring.select_terms(pool, stats, budget,
                                          tune=term_scoring.tuning())
        result.terms_queried = len(terms)
        progress.start_platform(platform_name, len(terms))

        logger.info(
            f"Scraping {platform_name} for '{item_name}' with {len(terms)}/"
            f"{len(pool)} terms"
        )

        # One query for every platform_id we already have, instead of a SELECT
        # per scraped listing (~500 round-trips per platform per cycle).
        seen = set(
            session.execute(
                select(Listing.platform_id).where(Listing.platform == platform_name)
            ).scalars().all()
        )

        def on_term(term, listings, seconds):
            """Store and queue this term's results before the next query runs.

            Waiting for the whole platform meant a listing found by ricardo's
            first term sat unevaluated for the following 30 minutes.

            Returns how many were new to the database, which is what the
            scraper logs -- it has no way to work that out for itself.
            """
            ids = _store_listings(session, search_item_id, listings, seen)
            result.found += len(listings)
            result.new_ids.extend(ids)
            result.term_records.append(
                TermRecord(term=term, listing_ids=ids, seconds=seconds)
            )
            if ids:
                eval_queue.submit(ids)
            progress.advance(platform_name, len(listings), len(ids))
            return len(ids)

        scraper = scraper_cls(timeout=cfg.request_timeout_seconds)
        scraper.search_multiple(terms, on_term=on_term)
    except Exception as e:
        logger.error(f"Scraping {platform_name} for '{item_name}' failed: {e}")
        result.error = str(e)[:500]
    finally:
        result.seconds = round(time.monotonic() - started, 1)
        progress.finish_platform(platform_name)
        session.close()

    return result


def _scrape_search_item(
    session, search_item: SearchItem, run: ScrapeRun
) -> tuple[list[int], list[PlatformResult]]:
    """Scrape all platforms for one search item.

    Returns the new listing IDs and the per-platform records, which the caller
    folds into the term scores once evaluation has finished.
    """
    cfg = get_config()

    # Use the stable candidate pool, generating it only if this item has none.
    # Regenerating every cycle made per-term effectiveness scoring impossible
    # (a decayed average is meaningless if the term may not exist next run) and
    # spent one AI call per cycle for no benefit.
    pool = get_term_pool(search_item)

    all_platforms = search_item.platforms or ["tutti"]
    enabled_shops = app_settings.get_enabled_shops()
    platforms = [p for p in all_platforms if p in enabled_shops]

    if not platforms:
        logger.info(f"All platforms disabled for '{search_item.name}', skipping")
        return [], []

    # Read these once: the ORM object belongs to this thread's session and must
    # not be touched from the platform threads.
    item_id, item_name = search_item.id, search_item.name

    if getattr(cfg, "parallel_platforms", True) and len(platforms) > 1:
        with ThreadPoolExecutor(
            max_workers=len(platforms), thread_name_prefix="scrape"
        ) as pool_exec:
            results = list(pool_exec.map(
                lambda p: _scrape_platform(item_id, item_name, p, pool, cfg),
                platforms,
            ))
    else:
        results = [
            _scrape_platform(item_id, item_name, p, pool, cfg) for p in platforms
        ]

    new_ids: list[int] = []
    for result in results:
        run.listings_found = (run.listings_found or 0) + result.found
        new_ids.extend(result.new_ids)

    # Set once, not per platform: new_ids accumulates across platforms, so
    # adding len(new_ids) inside the loop counted earlier platforms again on
    # every pass (2 platforms -> 2A+B instead of A+B).
    run.listings_new = len(new_ids)

    logger.info(
        f"'{search_item.name}': {run.listings_found} found, {len(new_ids)} new"
    )
    return new_ids, results


def _record_platform_stats(
    session, run: ScrapeRun, results: list[PlatformResult]
) -> None:
    """Store what each marketplace contributed to this run.

    `ScrapeRun`'s own counters are sums, which hide the thing worth seeing: a
    run finding 400 listings reads very differently if 390 came from one
    marketplace at a 0.1% hit rate.
    """
    ids = [i for r in results for i in r.new_ids]
    verdicts: dict[int, tuple] = {}
    for chunk in (ids[i:i + 500] for i in range(0, len(ids), 500)):
        rows = session.execute(
            select(Listing.id, Listing.is_relevant, Listing.passed_filters)
            .where(Listing.id.in_(chunk))
        ).all()
        verdicts.update({row[0]: (row[1], row[2]) for row in rows})

    for result in results:
        outcomes = [verdicts.get(i, (None, None)) for i in result.new_ids]
        session.add(ScrapeRunPlatform(
            scrape_run_id=run.id,
            platform=result.platform,
            terms_queried=result.terms_queried,
            terms_available=result.terms_available,
            listings_found=result.found,
            listings_new=len(result.new_ids),
            listings_relevant=sum(1 for rel, _ in outcomes if rel is True),
            listings_passed=sum(1 for _, ok in outcomes if ok is True),
            seconds=result.seconds,
            error_message=result.error,
        ))
    session.commit()


def _record_term_observations(
    session, search_item_id: int, results: list[PlatformResult]
) -> None:
    """Fold this run's outcome into each queried term's score.

    Called only after the evaluation queue has drained, because the reward is
    relevance and relevance isn't known until the model has answered. Terms that
    found nothing are recorded too -- a term going quiet is exactly the signal
    that should demote it.
    """
    all_ids = [i for r in results for i in r.new_ids]
    relevance: dict[int, bool | None] = {}
    for chunk in (all_ids[i:i + 500] for i in range(0, len(all_ids), 500)):
        rows = session.execute(
            select(Listing.id, Listing.is_relevant).where(Listing.id.in_(chunk))
        ).all()
        relevance.update({row[0]: row[1] for row in rows})

    for result in results:
        for record in result.term_records:
            verdicts = [relevance.get(i) for i in record.listing_ids]
            term_scoring.record_observation(
                session,
                search_item_id=search_item_id,
                platform=result.platform,
                term=record.term,
                commits=len(record.listing_ids),
                relevant=sum(1 for v in verdicts if v is True),
                # Prefiltered listings never reach the model and leave
                # is_relevant NULL; they say nothing about the term.
                evaluated=sum(1 for v in verdicts if v is not None),
                query_seconds=record.seconds,
            )
    session.commit()


def regenerate_all_terms() -> None:
    """Grow every enabled item's term pool. No longer scheduled — the pool is
    stable by design, and terms are added on demand via the UI. Kept for manual
    invocation."""
    session = get_session()
    try:
        items = session.execute(
            select(SearchItem).where(SearchItem.enabled == True)
        ).scalars().all()

        for item in items:
            logger.info(f"Regenerating terms for '{item.name}'")
            generate_search_terms(item, merge=True)

    except Exception as e:
        logger.error(f"Term regeneration failed: {e}")
    finally:
        session.close()
