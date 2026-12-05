"""Background hunt drafting.

Drafting a hunt is one AI call that also writes a 400-900 word knowledge base,
so it takes 60-180 seconds -- measured at 97s for a mid-sized category. Holding
an HTTP request open that long does not work:

  * the Cloudflare tunnel in front of this dashboard cuts the connection at
    100 seconds with a 524, which lands right on top of the typical runtime;
  * reloading or navigating during the wait throws the work away, with nothing
    on screen to say it was ever running.

So the POST starts a job and returns immediately, and the UI polls until the
hunt exists. Jobs live in memory: a restart loses them, which is the right
trade for something whose entire life is two minutes.
"""

import logging
import threading
import uuid
from typing import Callable

from dealcourier.timeutil import utc_now

logger = logging.getLogger("dealcourier.web.generation")

# Finished jobs stay listed so the UI still shows the result -- or the failure
# -- when the poll that should have collected it was missed because the tab was
# in the background. Dismissing one drops it early.
RETAIN_SECONDS = 1800

_lock = threading.Lock()
_jobs: dict[str, dict] = {}


def start(request: str, persist: Callable[[dict], dict],
          draft: Callable[[str], dict | None], owner_id: int | None = None) -> dict:
    """Kick off a draft-and-create job and return its initial snapshot.

    `draft` produces the field dict and `persist` turns it into a real hunt;
    both are injected so this module never imports the router that calls it.
    """
    job_id = uuid.uuid4().hex[:12]
    job = {
        "id": job_id,
        "owner_id": owner_id,
        "request": request,
        "status": "running",
        "started_at": utc_now(),
        "finished_at": None,
        "item": None,
        "error": None,
    }
    with _lock:
        _prune()
        _jobs[job_id] = job

    thread = threading.Thread(
        target=_run, args=(job_id, request, persist, draft),
        name=f"hunt-draft-{job_id}", daemon=True,
    )
    thread.start()
    logger.info(f"Drafting a hunt in the background: {request[:120]}")
    return _public(job)


def _run(job_id: str, request: str, persist, draft) -> None:
    try:
        fields = draft(request)
        if fields is None:
            _finish(job_id, error="The model did not return a usable hunt. "
                                  "Check the API key and the log.")
            return
        item = persist(fields)
        # The create endpoint reports failures in the body rather than raising,
        # so an error there has to be lifted out or the job would look fine
        # while nothing was written.
        if isinstance(item, dict) and item.get("error"):
            _finish(job_id, error=item["error"])
            return
        _finish(job_id, item=item)
        logger.info(f"Created hunt '{item.get('name')}' from a description")
    except Exception as e:
        logger.exception("Hunt drafting failed")
        _finish(job_id, error=str(e))


def _finish(job_id: str, item: dict | None = None, error: str | None = None) -> None:
    with _lock:
        job = _jobs.get(job_id)
        if job is None:      # dismissed while it was still running
            return
        job["status"] = "error" if error else "done"
        job["item"] = item
        job["error"] = error
        job["finished_at"] = utc_now()


def all_jobs(owner_id: int | None = None) -> list[dict]:
    """This user's jobs worth showing (everyone's, with hunts shared), oldest first."""
    from dealcourier.users import SHARED

    with _lock:
        _prune()
        jobs = sorted((j for j in _jobs.values() if SHARED or j["owner_id"] == owner_id),
                      key=lambda j: j["started_at"])
        return [_public(j) for j in jobs]


def dismiss(job_id: str, owner_id: int | None = None) -> bool:
    from dealcourier.users import SHARED

    with _lock:
        if job_id not in _jobs or (not SHARED and _jobs[job_id].get("owner_id") != owner_id):
            return False
        return _jobs.pop(job_id, None) is not None


def _prune() -> None:
    """Drop finished jobs past their retention. Caller holds the lock."""
    now = utc_now()
    for job_id, job in list(_jobs.items()):
        finished = job["finished_at"]
        if finished and (now - finished).total_seconds() > RETAIN_SECONDS:
            del _jobs[job_id]


def _public(job: dict) -> dict:
    """The shape the UI polls.

    Elapsed time is computed here rather than in the browser so a client whose
    clock is off does not render a negative timer.
    """
    end = job["finished_at"] or utc_now()
    item = job["item"] or {}
    return {
        "id": job["id"],
        "request": job["request"],
        "status": job["status"],
        "elapsed_seconds": max(0, int((end - job["started_at"]).total_seconds())),
        "item_id": item.get("id"),
        "name": item.get("name"),
        "error": job["error"],
    }


def reset() -> None:
    """Clear the registry. Tests only."""
    with _lock:
        _jobs.clear()
