"""Background hunt drafting.

"Describe a hunt" used to draft and create inside one HTTP request. Drafting
measures ~97 seconds against a real model, which is longer than the Cloudflare
tunnel will hold a connection open (100s) and long enough that any reload threw
the work away — with nothing on screen to say it had ever started. The button
looked inert and no hunt appeared, which is exactly how it was reported.

These cover the contract the UI depends on: the call returns before the work
finishes, the hunt gets created anyway, and a failure is reported rather than
leaving a row spinning forever.
"""

import time

import pytest

from dealcourier.web import generation_jobs


@pytest.fixture(autouse=True)
def clean_registry():
    generation_jobs.reset()
    yield
    generation_jobs.reset()


def wait_for(job_id: str, status: str, timeout: float = 3.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = next((j for j in generation_jobs.all_jobs() if j["id"] == job_id), None)
        if job and job["status"] == status:
            return job
        time.sleep(0.01)
    raise AssertionError(f"job never reached {status}: {generation_jobs.all_jobs()}")


def test_start_returns_before_the_draft_is_finished():
    """The whole point: the response cannot wait on the model."""
    released = []

    def slow_draft(request):
        time.sleep(0.3)
        released.append(request)
        return {"name": request}

    started = time.time()
    job = generation_jobs.start(
        "sewing machines", persist=lambda d: dict(d, id=7), draft=slow_draft
    )

    assert time.time() - started < 0.2
    assert job["status"] == "running"
    assert released == []

    wait_for(job["id"], "done")


def test_a_finished_job_carries_the_hunt_it_created():
    """The UI needs the id to highlight the new row, and the placeholder is only
    removed once the hunt exists."""
    job = generation_jobs.start(
        "espresso machines",
        persist=lambda draft: {"id": 42, "name": draft["name"]},
        draft=lambda request: {"name": "Espresso machines"},
    )
    done = wait_for(job["id"], "done")

    assert done["item_id"] == 42
    assert done["name"] == "Espresso machines"
    assert done["error"] is None


def test_a_model_that_returns_nothing_is_reported_not_swallowed():
    job = generation_jobs.start(
        "nonsense", persist=lambda d: d, draft=lambda request: None
    )
    failed = wait_for(job["id"], "error")
    assert "model" in failed["error"].lower()


def test_a_creation_error_surfaces_as_a_failed_job():
    """create_search_item reports failures in the body instead of raising, so a
    job that ignored the return value would look successful while nothing was
    written."""
    job = generation_jobs.start(
        "air conditioners",
        persist=lambda draft: {"error": "NOT NULL constraint failed"},
        draft=lambda request: {"name": "Air conditioners"},
    )
    failed = wait_for(job["id"], "error")
    assert failed["error"] == "NOT NULL constraint failed"
    assert failed["item_id"] is None


def test_an_exception_in_the_worker_does_not_leave_the_job_running():
    """Otherwise the row spins forever and the user is back where they started."""
    def boom(request):
        raise RuntimeError("connection reset")

    job = generation_jobs.start("anything", persist=lambda d: d, draft=boom)
    failed = wait_for(job["id"], "error")
    assert "connection reset" in failed["error"]


def test_the_request_text_is_kept_so_the_row_has_a_label():
    job = generation_jobs.start(
        "vintage Bernina sewing machines",
        persist=lambda d: {"id": 1, "name": "x"},
        draft=lambda r: {"name": "x"},
    )
    assert job["request"] == "vintage Bernina sewing machines"


def test_dismissing_removes_the_job():
    job = generation_jobs.start(
        "x", persist=lambda d: {"id": 1}, draft=lambda r: {"name": "x"}
    )
    wait_for(job["id"], "done")

    assert generation_jobs.dismiss(job["id"]) is True
    assert generation_jobs.all_jobs() == []
    assert generation_jobs.dismiss(job["id"]) is False


def test_dismissing_a_running_job_does_not_crash_the_worker():
    """The UI dismisses optimistically, so the worker can finish into a job
    that is no longer there."""
    def slow_draft(request):
        time.sleep(0.2)
        return {"name": request}

    job = generation_jobs.start(
        "x", persist=lambda d: {"id": 1}, draft=slow_draft
    )
    generation_jobs.dismiss(job["id"])
    time.sleep(0.4)
    assert generation_jobs.all_jobs() == []


def test_finished_jobs_are_pruned_once_they_are_stale(monkeypatch):
    """They are kept for a while so a backgrounded tab still sees the result,
    but they must not accumulate for the life of the process."""
    job = generation_jobs.start(
        "x", persist=lambda d: {"id": 1}, draft=lambda r: {"name": "x"}
    )
    wait_for(job["id"], "done")

    monkeypatch.setattr(generation_jobs, "RETAIN_SECONDS", 0)
    time.sleep(0.01)
    assert generation_jobs.all_jobs() == []
