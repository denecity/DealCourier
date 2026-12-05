"""The scheduler (v3 stage 4): one thread per connector, adaptive pacing,
fair share per hunt, the action log and its daily rollups.

Workers are driven step by step here, without their threads, so every test
is deterministic. Evaluation is not run: `queued` collects what intake hands
to the evaluation queue, and verdicts are written with conftest.judge.
"""

import random
from datetime import timedelta

import pytest
from conftest import fake_connectors, fake_listing, hunt_items, judge
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from dealcourier import settings as app_settings
from dealcourier import users
from dealcourier.config import set_config_value
from dealcourier.db.engine import get_session
from dealcourier.db.models import ActionLog, ActionRollup, SearchItem, SearchTermStat
from dealcourier.scheduler import runner
from dealcourier.timeutil import utc_now


def make_hunts(*names, platforms=("tutti",), owner_id=None) -> list[int]:
    session = get_session()
    try:
        items = [SearchItem(name=n, enabled=True, platforms=list(platforms), owner_id=owner_id,
                            created_at=utc_now(), updated_at=utc_now()) for n in names]
        session.add_all(items)
        session.commit()
        return [i.id for i in items]
    finally:
        session.close()


def per_term(counts: dict):
    """A fake search: `counts` maps term -> how many listings it finds."""
    def _search(self, term):
        return [fake_listing(self.platform, f"{self.platform}-{term}-{i}", f"{term} {i}", 100,
                             f"https://example.test/{self.platform}/{term}/{i}", postcode="8001")
                for i in range(counts.get(term, 0))]
    return _search


def make_worker(search, name="tutti") -> runner.Worker:
    return runner.Worker(name, fake_connectors(search, names=(name,))[name])


@pytest.fixture()
def queued(db, monkeypatch):
    pairs = []
    monkeypatch.setattr("dealcourier.pipeline.submit", pairs.extend)
    return pairs


@pytest.fixture()
def pools(monkeypatch):
    """hunt id -> term pool, in place of the AI-generated one."""
    by_hunt = {}
    monkeypatch.setattr(runner, "get_term_pool", lambda hunt: list(by_hunt.get(hunt.id, ["widget"])))
    return by_hunt


def actions(**where) -> list[ActionLog]:
    session = get_session()
    try:
        return session.scalars(select(ActionLog).filter_by(**where).order_by(ActionLog.id)).all()
    finally:
        session.close()


# ─── One query ──────────────────────────────────────────────────────

def test_a_query_is_stored_queued_logged_and_attributed(queued, pools):
    hunt, = make_hunts("Lamps")
    entry = make_worker(per_term({"widget": 3})).step()

    assert (entry["found"], entry["new"], entry["result"]) == (3, 3, "ok")
    logged, = actions()
    assert (logged.connector, logged.hunt_id, logged.action, logged.query) == ("tutti", hunt, "text", "widget")
    assert [i.search_term for i in hunt_items(hunt)] == ["widget"] * 3
    assert len(queued) == 3


def test_a_repeat_query_finds_nothing_new(queued, pools):
    make_hunts("Lamps")
    worker = make_worker(per_term({"widget": 3}))
    worker.step()
    assert worker.step()["new"] == 0


def test_terms_are_scored_on_relevance_once_judged(queued, pools):
    """The reward is relevance, which is only known once the model has
    answered; a term that found nothing is scored straight away."""
    hunt, = make_hunts("Lamps")
    pools[hunt] = ["good", "empty"]
    worker = make_worker(per_term({"good": 3}))
    worker.step()
    worker.step()
    worker.settle()
    session = get_session()
    stats = lambda: {s.term: s for s in session.scalars(select(SearchTermStat))}
    assert set(stats()) == {"empty"}            # "good" is still being judged

    for i, item in enumerate(hunt_items(hunt)):
        judge(hunt, item.id, False, is_relevant=i < 2)
    worker.settle()
    session.commit()
    good = stats()["good"]
    assert (good.total_commits, good.total_relevant, good.total_evaluated) == (3, 2, 3)
    assert stats()["empty"].total_commits == 0
    session.close()


def test_a_term_in_flight_is_not_picked_again(queued, pools):
    hunt, = make_hunts("Lamps")
    pools[hunt] = ["a", "b"]
    worker = make_worker(per_term({"a": 1, "b": 1}))
    assert {worker.step()["query"], worker.step()["query"]} == {"a", "b"}


def test_a_listing_two_hunts_find_appears_in_both(queued, pools):
    a, b = make_hunts("A", "B")
    worker = make_worker(per_term({"widget": 1}))
    worker.step()
    worker.step()
    assert len(hunt_items(a)) == len(hunt_items(b)) == 1
    assert hunt_items(a)[0].id == hunt_items(b)[0].id


def test_only_hunts_using_the_connector_are_served(queued, pools):
    make_hunts("Elsewhere", platforms=("ricardo",))
    assert make_worker(per_term({"widget": 1})).step() is None


# ─── Fair share ─────────────────────────────────────────────────────

def test_hunts_share_a_connector_evenly(queued, pools):
    ids = make_hunts("A", "B", "C")
    worker = make_worker(per_term({}))
    for _ in range(30):
        worker.step()
    assert [len(actions(hunt_id=h)) for h in ids] == [10, 10, 10]


def test_a_new_hunt_joins_at_par(queued, pools):
    """Not at zero: a fresh hunt would otherwise have the connector to itself
    until it had caught up with hours of the others' queries."""
    make_hunts("A", "B")
    worker = make_worker(per_term({}))
    for _ in range(20):
        worker.step()
    new, = make_hunts("C")
    for _ in range(9):
        worker.step()
    assert 2 <= len(actions(hunt_id=new)) <= 4


def test_run_now_serves_that_hunt_first(queued, pools):
    a, b = make_hunts("A", "B")
    worker = make_worker(per_term({}))
    worker.step()                       # A goes first...
    worker.priority.append(a)           # ...but asked for, it goes again
    assert worker.step()["hunt_id"] == a


# ─── Pacing ─────────────────────────────────────────────────────────

def test_the_gap_follows_the_yield():
    assert runner.next_gap(10, 2, new=3) == pytest.approx(7)
    assert runner.next_gap(10, 2, new=0) == pytest.approx(12.5)
    assert runner.next_gap(10, 2, error="transient") == 20
    assert runner.next_gap(10, 2, error="blocked") == 40
    assert runner.next_gap(2.5, 2, new=1) == 2           # the floor
    assert runner.next_gap(280, 2, new=0) == runner.CEILING


def test_blocked_three_times_trips_the_breaker(queued, pools):
    make_hunts("A")

    def blocked(self, term):
        self._fail("blocked", "403")
        return []

    worker = make_worker(blocked)
    for _ in range(3):
        worker.step()
    assert worker.next_at - runner.clock() > runner.CEILING * 10
    assert worker.status()["state"] == "breaker"
    assert {a.error_class for a in actions()} == {"blocked"}


def test_the_hourly_cap_holds(queued, pools):
    make_hunts("A")
    worker = make_worker(per_term({}))
    worker.cls.max_per_hour = 2
    worker.step()
    worker.step()
    worker.next_at = 0
    assert worker.wait() > 3500


def test_pause_stops_queries_and_run_now_overrides_it(queued, pools, monkeypatch):
    make_hunts("A")
    worker = make_worker(per_term({}))
    worker.next_at = 0
    monkeypatch.setattr(runner, "_paused", True)
    assert worker.wait() == 30
    worker.forced = True
    assert worker.wait() == 0
    # A connector switched off stays off, even when asked to run.
    app_settings.set_enabled_shops(["ricardo"])
    assert worker.wait() == 30 and worker.status()["state"] == "off"


def test_a_day_of_pacing_stays_in_bounds_and_fair(queued, pools, monkeypatch):
    """The stage's done-criterion, replayed on a simulated clock: every gap
    between the connector's floor and the five-minute ceiling (the breaker
    aside), and every hunt within ±20 % of an even share."""
    ids = make_hunts("A", "B", "C")
    now = [0.0]
    monkeypatch.setattr(runner, "clock", lambda: now[0])
    rng = random.Random(4)
    served = {h: 0 for h in ids}

    def act(self, hunt, query, label, decay):
        served[hunt.id] += 1
        error = "transient" if rng.random() < 0.03 else None
        return 5, (0 if error or rng.random() > 0.3 else rng.randint(1, 4)), error, rng.uniform(0.3, 1.5), None

    monkeypatch.setattr(runner.Worker, "act", act)
    monkeypatch.setattr(runner.Worker, "log", lambda self, *a: None)
    worker = make_worker(per_term({}))
    worker.next_at = 0
    while now[0] < 24 * 3600:
        wait = worker.wait()
        if wait > 0:
            now[0] += wait
            continue
        worker.step()
        gap = worker.next_at - now[0]
        assert worker.floor - 1e-6 <= gap <= runner.CEILING + 1e-6, gap
        assert gap >= worker.cls.min_gap - 1e-6
    mean = sum(served.values()) / len(served)
    assert all(abs(n - mean) <= 0.2 * mean for n in served.values()), served
    assert sum(served.values()) <= 24 * worker.cls.max_per_hour


# ─── Action log ─────────────────────────────────────────────────────

def test_complete_days_roll_up_once_and_old_rows_go(db):
    now = utc_now()
    session = get_session()
    for at, connector, new in [(now - timedelta(days=40), "tutti", 1), (now - timedelta(days=2), "tutti", 2),
                               (now - timedelta(days=2), "tutti", 3), (now, "tutti", 4)]:
        session.add(ActionLog(at=at, connector=connector, hunt_id=1, action="text", query="x",
                              result="ok", found=5, new=new))
    session.commit()
    session.close()

    assert runner.roll_up() == 2
    assert runner.roll_up() == 0
    session = get_session()
    rollups = {r.day: r for r in session.scalars(select(ActionRollup))}
    two_days = (now - timedelta(days=2)).date().isoformat()
    assert rollups[two_days].actions == 2 and rollups[two_days].new == 5
    assert len(rollups) == 2
    assert [a.new for a in session.scalars(select(ActionLog).order_by(ActionLog.at))] == [2, 3, 4]
    session.close()


def test_users_see_only_their_own_hunts_actions(db, per_user):
    from dealcourier.web.auth import current_user_id
    from dealcourier.web.routers import scheduler

    set_config_value("allowed_emails", "a@example.org, b@example.org")
    session = get_session()
    users.sync(session)
    a, b = (users.user_id_for_email(session, e) for e in ("a@example.org", "b@example.org"))
    session.close()
    mine, = make_hunts("A's", owner_id=a)
    theirs, = make_hunts("B's", owner_id=b)
    session = get_session()
    for hunt in (mine, theirs, None):
        session.add(ActionLog(connector="tutti", hunt_id=hunt, action="text", query=f"q{hunt}", result="ok"))
    session.commit()
    session.close()

    app = FastAPI()
    app.include_router(scheduler.router, prefix="/api")
    app.dependency_overrides[current_user_id] = lambda: b
    seen = TestClient(app).get("/api/actions").json()["actions"]
    assert [x["hunt"] for x in seen] == ["B's"]
    assert TestClient(app).post(f"/api/scheduler/hunts/{mine}/run").status_code == 404
    app.dependency_overrides[current_user_id] = lambda: a          # the admin sees everything
    assert len(TestClient(app).get("/api/actions").json()["actions"]) == 3


def test_a_run_opens_onto_its_listings_and_its_log(queued, pools, tmp_path, monkeypatch):
    """A run keeps the listings it brought in, so its details show what each
    hunt made of them; the admin also gets the run's own log lines: its
    connector thread during the run, and later lines naming its listings."""
    from datetime import timezone

    from dealcourier.web.auth import current_user_id
    from dealcourier.web.routers import scheduler

    hunt, = make_hunts("Lamps")
    make_worker(per_term({"widget": 2})).step()
    logged, = actions()
    first, second = (i for _, i in logged.listings)
    assert logged.listings == [[hunt, first], [hunt, second]]
    judge(hunt, first, True, rank=72.0)

    def at(delta):  # the log file's local time
        t = (logged.at + timedelta(seconds=delta)).replace(tzinfo=timezone.utc).astimezone()
        return t.strftime("%Y-%m-%d %H:%M:%S")

    log = tmp_path / "run.log"
    log.write_text("\n".join([
        f"{at(-60)} | INFO    | conn-tutti     | dealcourier.scheduler | an earlier run",
        f"{at(0)} | INFO    | conn-tutti     | dealcourier.scheduler | tutti 2 found, 2 new",
        f"{at(0)} | INFO    | conn-ricardo   | dealcourier.scheduler | another connector",
        f"{at(30)} | INFO    | pipeline-1     | dealcourier.pipeline.ai | Judged listing {first} 'widget 0'",
        f"{at(30)} | INFO    | pipeline-1     | dealcourier.pipeline.ai | Judged listing 99999 'other'",
    ]) + "\n", encoding="utf-8")
    set_config_value("log_file", str(log))

    app = FastAPI()
    app.include_router(scheduler.router, prefix="/api")
    app.dependency_overrides[current_user_id] = lambda: users.admin_id(get_session())
    assert TestClient(app).get("/api/actions").json()["actions"][0]["id"] == logged.id
    run = TestClient(app).get(f"/api/actions/{logged.id}").json()
    assert [(l["id"], l["state"], l["rank"], l["hunt"]) for l in run["listings"]] == [
        (first, "passed", 72.0, "Lamps"), (second, "new", None, "Lamps")]
    assert [e["message"] for e in run["log"]] == ["tutti 2 found, 2 new", f"Judged listing {first} 'widget 0'"]


# ─── Pipeline worker pool ────────────────────────────────────────────

def test_pool_takes_hunts_in_turn_and_cheap_phases_first(monkeypatch):
    """§6: hunts round-robin, and every queued cheap phase before any AI
    phase, so a burst from one hunt cannot starve another."""
    from dealcourier import pipeline

    monkeypatch.setattr(pipeline, "_queues", ({}, {}))
    pipeline.submit([(1, 10), (1, 11), (1, 12), (2, 20)])
    pipeline.submit([(3, 30)], phase=1, ms=5)
    pipeline.submit([(2, 21)])
    taken = [pipeline._take()[:3] for _ in range(6)]
    assert taken == [(0, 1, 10), (0, 2, 20), (0, 1, 11), (0, 2, 21), (0, 1, 12), (1, 3, 30)]
    assert pipeline.pending() == 0
