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

    # The alert mailbox. Scheduled unconditionally and cheap when unused: the
    # job itself checks whether a mailbox is configured, so setting one up in
    # the dashboard takes effect without a restart.
    scheduler.add_job(
        run_mail_poll,
        "interval",
        minutes=max(1, cfg.mail_alert_poll_minutes),
        id="mail_alerts",
        replace_existing=True,
        next_run_time=datetime.now().astimezone() + timedelta(seconds=30),
        misfire_grace_time=120,
        max_instances=1,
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


def run_mail_poll() -> None:
    """Import Homegate/Comparis alert emails. Respects the schedule's pause."""
    from dealcourier.realestate import mailalerts

    cfg = get_config()
    if not (cfg.mail_alert_user and cfg.mail_alert_password):
        return
    if app_settings.get_schedule_paused():
        return
    result = mailalerts.poll()
    if result.get("emails"):
        logger.info(
            f"Mail alerts: {result['emails']} email(s), {result['listings']} listing(s), "
            f"{result.get('new', 0)} new, {result.get('price_updates', 0)} price update(s), "
            f"{result.get('skipped', 0)} outside every hunt"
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
    """Execute one full scrape -> evaluate -> filter -> notify cycle.

    Every enabled hunt is scraped in the same cycle, but each marketplace is
    visited by exactly ONE worker shared across all of them. That is the whole
    point: ricardo's 30s inter-request delay is per marketplace, so looping
    hunts one at a time meant three hunts cost three separate ~20-minute
    ricardo passes. One worker keeps a cycle bounded no matter how many hunts
    exist -- it has to fit inside the scrape interval.
    """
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

        enabled_shops = app_settings.get_enabled_shops()
        plans: list[HuntPlan] = []

        # Everything touching the ORM happens here, on this thread. The
        # marketplace workers get plain data only.
        for item in search_items:
            kind = item.kind or "goods"
            allowed = (app_settings.PROPERTY_PLATFORMS if kind == "property"
                       else app_settings.GOODS_PLATFORMS)
            platforms = [p for p in (item.platforms or ["tutti"])
                         if p in enabled_shops and p in allowed
                         # Email-fed sources arrive through the mailbox poller.
                         and p not in app_settings.MAIL_PLATFORMS]
            if not platforms:
                logger.info(f"All marketplaces disabled for '{item.name}', skipping")
                continue

            run = ScrapeRun(search_item_id=item.id, started_at=utc_now())
            session.add(run)
            session.commit()

            plans.append(HuntPlan(
                item_id=item.id,
                name=item.name,
                run_id=run.id,
                platforms=platforms,
                # Generated only if this hunt has no pool yet. Property hunts
                # search by place, not by term, and never get one.
                pool=get_term_pool(item) if kind == "goods" else [],
                tuning=term_scoring.tuning(item),
                kind=kind,
                criteria=dict(item.property_criteria or {}),
            ))

        if not plans:
            logger.info("Nothing to scrape this cycle.")
            return

        progress.start_cycle([p.name for p in plans])
        try:
            results = _scrape_all(session, plans, cfg)
        finally:
            progress.finish_cycle()

        # One drain for the whole cycle. The workers queued listings as they
        # went, so most of this has already happened in parallel with scraping.
        if any(r.new_ids for hunt in results.values() for r in hunt):
            logger.info(f"Scraping done; draining {eval_queue.pending()} evaluation(s)")
            eval_queue.wait_idle()

        cycle_new = cycle_evaluated = cycle_passed = cycle_sent = 0
        for plan in plans:
            hunt_results = results.get(plan.item_id, [])
            run = session.get(ScrapeRun, plan.run_id)
            new_ids = [i for r in hunt_results for i in r.new_ids]
            try:
                run.listings_found = sum(r.found for r in hunt_results)
                run.listings_new = len(new_ids)

                if new_ids:
                    run.listings_evaluated = _count_evaluated(session, new_ids)
                    run.listings_passed = _count_passed(session, new_ids)
                    # Workers already notify the instant a listing passes; this
                    # is a backstop for anything that slipped through and is
                    # normally a no-op.
                    late = send_notifications_for_passed(new_ids)
                    if late:
                        logger.warning(f"{late} notification(s) sent late by the backstop")
                    run.notifications_sent = _count_notified(session, new_ids)

                _record_term_observations(session, plan.item_id, hunt_results)
                _record_platform_stats(session, run, hunt_results)

                run.finished_at = utc_now()
                run.status = "completed"
                errors = [r.error for r in hunt_results if r.error]
                if errors:
                    run.error_message = "; ".join(errors)[:500]
                session.commit()

                cycle_new += len(new_ids)
                cycle_evaluated += run.listings_evaluated
                cycle_passed += run.listings_passed
                cycle_sent += run.notifications_sent
            except Exception as e:
                session.rollback()
                run = session.get(ScrapeRun, plan.run_id)
                run.finished_at = utc_now()
                run.status = "failed"
                run.error_message = str(e)[:500]
                session.commit()
                logger.error(f"Post-processing failed for '{plan.name}': {e}")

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
        progress.finish_cycle()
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


@dataclass
class HuntPlan:
    """One hunt's participation in a cycle, as plain data.

    Built on the scheduler thread so the marketplace workers never touch an ORM
    object -- SQLAlchemy instances belong to the session that loaded them.
    """

    item_id: int
    name: str
    run_id: int
    platforms: list[str]
    pool: list[str]
    tuning: term_scoring.Tuning
    kind: str = "goods"
    criteria: dict = field(default_factory=dict)


def _term_budget(session, search_item_id: int, platform: str,
                 pool_size: int, share: float, cfg) -> int:
    """How many terms this hunt may query on this marketplace.

    Derived from measured request time plus the configured delay rather than a
    fixed number, so ricardo's 30s delay produces ~40 terms where tutti's 2s
    produces the whole pool, without either being hand-tuned.

    `share` is this hunt's slice of the marketplace's global budget. The budget
    is global and split evenly, so adding a hunt shortens everyone's list rather
    than lengthening the cycle -- wall-clock has to stay inside the interval.

    There is no separate term cap any more: the time budget is the single
    answer to "how many terms does this marketplace get", and a second one was
    only ever a way for the two to disagree.
    """
    budget_minutes = (getattr(cfg, "platform_time_budget_minutes", 0.0) or 0.0) * share
    if budget_minutes <= 0:
        return pool_size

    delay = getattr(cfg, f"{platform}_delay_seconds", 1.0) or 0.0
    request = term_scoring.measured_request_seconds(
        session, search_item_id, platform, fallback=2.0
    )
    count = max(1, int((budget_minutes * 60) // (delay + request)))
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


def _interleave(assignments: list[tuple[int, list[str]]]) -> list[tuple[int, str]]:
    """Round-robin one term at a time from each hunt.

    Same total wall-clock as running hunt-by-hunt, but the second hunt's first
    alert arrives in minute 1 rather than after the first hunt's entire list.
    On ricardo that is the difference between a minute and twenty.
    """
    ordered: list[tuple[int, str]] = []
    longest = max((len(terms) for _, terms in assignments), default=0)
    for index in range(longest):
        for hunt_id, terms in assignments:
            if index < len(terms):
                ordered.append((hunt_id, terms[index]))
    return ordered


def _scrape_marketplace(
    platform: str, plans: list[HuntPlan], cfg
) -> dict[int, PlatformResult]:
    """Query one marketplace on behalf of every hunt that uses it.

    One scraper, one session, one `seen` set, and one delay honoured between
    ALL queries regardless of which hunt a term belongs to. Concurrency stops
    at the marketplace boundary -- running a single marketplace's terms in
    parallel would breach the delay that keeps us from being banned.
    """
    results = {
        p.item_id: PlatformResult(platform=platform, terms_available=len(p.pool))
        for p in plans
    }
    scraper_cls = SCRAPERS.get(platform)
    if scraper_cls is None:
        logger.warning(f"Unknown platform: {platform}")
        for result in results.values():
            result.error = "Unknown platform"
        return results

    started = time.monotonic()
    session = get_session()
    try:
        share = 1.0 / len(plans)
        assignments: list[tuple[int, list[str]]] = []
        for plan in plans:
            stats = term_scoring.get_stats(session, plan.item_id, platform)
            budget = _term_budget(session, plan.item_id, platform,
                                  len(plan.pool), share, cfg)
            terms = term_scoring.select_terms(plan.pool, stats, budget,
                                              tune=plan.tuning)
            assignments.append((plan.item_id, terms))
            results[plan.item_id].terms_queried = len(terms)

        ordered = _interleave(assignments)
        if not ordered:
            return results

        summary = ", ".join(
            f"{plan.name} {len(terms)}"
            for plan, (_, terms) in zip(plans, assignments)
        )
        logger.info(
            f"Scraping {platform}: {len(ordered)} terms across "
            f"{len(plans)} hunt(s) - {summary}"
        )
        progress.start_platform(platform, len(ordered))

        # One query for every platform_id we already have, instead of a SELECT
        # per scraped listing. Shared across hunts, which is what makes "the
        # first term to find a listing owns it" true rather than accidental.
        seen = set(
            session.execute(
                select(Listing.platform_id).where(Listing.platform == platform)
            ).scalars().all()
        )

        # search_multiple walks the term list in order, so the nth on_term call
        # corresponds to ordered[n] and tells us which hunt the listing is for.
        position = {"n": 0}

        def on_term(term, listings, seconds):
            index = position["n"]
            position["n"] += 1
            hunt_id = ordered[index][0] if index < len(ordered) else plans[0].item_id

            ids = _store_listings(session, hunt_id, listings, seen)
            result = results[hunt_id]
            result.found += len(listings)
            result.new_ids.extend(ids)
            result.term_records.append(
                TermRecord(term=term, listing_ids=ids, seconds=seconds)
            )
            if ids:
                eval_queue.submit(ids)
            progress.advance(platform, len(listings), len(ids))
            return len(ids)

        scraper = scraper_cls(timeout=cfg.request_timeout_seconds)
        scraper.search_multiple([term for _, term in ordered], on_term=on_term)
    except Exception as e:
        logger.error(f"Scraping {platform} failed: {e}")
        for result in results.values():
            result.error = str(e)[:500]
    finally:
        elapsed = round(time.monotonic() - started, 1)
        for result in results.values():
            result.seconds = elapsed
        progress.finish_platform(platform)
        session.close()

    return results


def _scrape_property(platform: str, plans: list[HuntPlan], cfg) -> dict[int, PlatformResult]:
    """Run one real-estate source for every property hunt that uses it."""
    from dealcourier.realestate import scrape as property_scrape

    results = {
        p.item_id: PlatformResult(
            platform=platform,
            terms_available=len((p.criteria or {}).get("areas") or []),
        )
        for p in plans
    }
    started = time.monotonic()
    session = get_session()
    try:
        seen = set(
            session.execute(
                select(Listing.platform_id).where(Listing.platform == platform)
            ).scalars().all()
        )
        progress.start_platform(platform, sum(r.terms_available for r in results.values()))

        def on_area(found: int, ids: list[int]) -> None:
            if ids:
                eval_queue.submit(ids)
            progress.advance(platform, found, len(ids))

        property_scrape.scrape_platform(platform, plans, results, session, seen, on_area)
        if platform == "flatfox":
            released = property_scrape.release_priority(session)
            if released:
                eval_queue.submit(released)
    except Exception as e:
        logger.error(f"Property scrape on {platform} failed: {e}")
        for result in results.values():
            result.error = str(e)[:500]
    finally:
        elapsed = round(time.monotonic() - started, 1)
        for result in results.values():
            result.seconds = elapsed
        progress.finish_platform(platform)
        session.close()
    return results


def _scrape_platform(platform: str, plans: list[HuntPlan], cfg) -> dict[int, PlatformResult]:
    """One worker per platform, whatever kinds of hunt use it.

    tutti serves both goods and property hunts. Running them in one worker,
    one after the other, keeps a single request stream against the site, which
    is what its delay protects.
    """
    goods = [p for p in plans if p.kind != "property"]
    homes = [p for p in plans if p.kind == "property"]
    results: dict[int, PlatformResult] = {}
    if goods:
        results.update(_scrape_marketplace(platform, goods, cfg))
    if homes:
        results.update(_scrape_property(platform, homes, cfg))
    return results


def _scrape_all(session, plans: list[HuntPlan], cfg) -> dict[int, list[PlatformResult]]:
    """Run every marketplace, each shared by the hunts that use it."""
    by_platform: dict[str, list[HuntPlan]] = {}
    for plan in plans:
        for platform in plan.platforms:
            by_platform.setdefault(platform, []).append(plan)

    collected: dict[int, list[PlatformResult]] = {p.item_id: [] for p in plans}

    def merge(results: dict[int, PlatformResult]) -> None:
        for item_id, result in results.items():
            collected[item_id].append(result)

    platforms = sorted(by_platform)
    if getattr(cfg, "parallel_platforms", True) and len(platforms) > 1:
        with ThreadPoolExecutor(
            max_workers=len(platforms), thread_name_prefix="scrape"
        ) as pool:
            for results in pool.map(
                lambda p: _scrape_platform(p, by_platform[p], cfg), platforms
            ):
                merge(results)
    else:
        for platform in platforms:
            merge(_scrape_platform(platform, by_platform[platform], cfg))

    for plan in plans:
        found = sum(r.found for r in collected[plan.item_id])
        new = sum(len(r.new_ids) for r in collected[plan.item_id])
        logger.info(f"'{plan.name}': {found} found, {new} new")
    return collected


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
