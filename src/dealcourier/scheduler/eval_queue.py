"""Background evaluation workers.

Scraping is dominated by waiting -- ricardo alone sleeps 30s between requests.
Evaluating listings only after all scraping finished left all of that time
idle. Listings are now handed to this queue the moment they're inserted, so
the AI evaluates the first platform's results while the next platform is
still being scraped.

Ordering guarantee the caller relies on: `wait_idle()` returns only once every
submitted listing has been fully processed, so the scrape run can then read
accurate per-run counters out of the database.

Requires SQLite WAL mode (enabled in db/engine.py) -- several workers write
concurrently with the scraper and the web server.
"""

import logging
import queue
import threading

logger = logging.getLogger("dealcourier.scheduler.eval_queue")

_queue: "queue.Queue[int | None]" = queue.Queue()
_workers: list[threading.Thread] = []
_lock = threading.Lock()
_started = False


def _worker_loop() -> None:
    # Imported lazily (this module loads at startup, before the DB and prompts
    # are ready) and referenced through the module rather than bound to a local
    # name, so the function is resolved per task. Binding it once at thread
    # start would freeze whatever was imported when the pool spun up.
    from dealcourier.ai import evaluator

    from dealcourier.notifications import discord

    while True:
        listing_id = _queue.get()
        try:
            if listing_id is None:  # shutdown sentinel
                return
            try:
                evaluator.evaluate_listing_single(listing_id)
                # Notify the instant this listing passes, rather than batching
                # at the end of the run. The whole point is reacting first, and
                # a deal evaluated in minute 1 of a 30-minute ricardo scrape
                # would otherwise sit unsent for 29 minutes.
                # No-ops for listings that didn't pass or were already notified.
                discord.send_notifications_for_passed([listing_id])
            except Exception as e:
                # Never let one bad listing kill a worker -- the queue would
                # then never drain and wait_idle() would block forever.
                logger.error(f"Evaluation crashed for listing {listing_id}: {e}")
        finally:
            _queue.task_done()


def start(workers: int) -> None:
    """Start the worker pool. Idempotent."""
    global _started
    with _lock:
        if _started:
            return
        count = max(1, workers)
        for i in range(count):
            t = threading.Thread(target=_worker_loop, name=f"eval-{i + 1}", daemon=True)
            t.start()
            _workers.append(t)
        _started = True
        logger.info(f"Evaluation queue started with {count} worker(s)")


def submit(listing_ids: list[int]) -> None:
    """Queue listings for evaluation. Returns immediately."""
    for listing_id in listing_ids:
        _queue.put(listing_id)


def wait_idle() -> None:
    """Block until every submitted listing has finished evaluating."""
    _queue.join()


def pending() -> int:
    """Approximate number of listings still queued (for status display)."""
    return _queue.qsize()


def stop() -> None:
    """Signal workers to exit. Used on shutdown."""
    global _started
    with _lock:
        if not _started:
            return
        for _ in _workers:
            _queue.put(None)
        _started = False
        _workers.clear()
        logger.info("Evaluation queue stopped")
