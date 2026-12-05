"""SQLAlchemy ORM models for DealCourier."""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    Integer,
    String,
    Text,
    JSON,
    ForeignKey,
    Index,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from dealcourier.timeutil import utc_now


class Base(DeclarativeBase):
    pass


class User(Base):
    """Someone allowed to sign in. Seeded from `allowed_emails`; see users.py."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    name: Mapped[str | None] = mapped_column(String, nullable=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    # SHA-256 of the user's MCP token. Only the hash is kept: the token is a
    # bearer credential in URL form, shown once when issued.
    mcp_token_hash: Mapped[str | None] = mapped_column(String, nullable=True, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)


class Place(Base):
    """A point that matters to one user: home, work, a hunt's commute anchor."""

    __tablename__ = "places"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    label: Mapped[str] = mapped_column(String, nullable=False)
    lat: Mapped[float] = mapped_column(Float, nullable=False)
    lon: Mapped[float] = mapped_column(Float, nullable=False)
    country: Mapped[str | None] = mapped_column(String, nullable=True)


class PushDevice(Base):
    """A browser that said yes to alerts, for one user: where its push service
    takes messages for it and the keys to encrypt them with (notifications/push)."""

    __tablename__ = "push_devices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    endpoint: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    p256dh: Mapped[str] = mapped_column(String, nullable=False)
    auth: Mapped[str] = mapped_column(String, nullable=False)
    label: Mapped[str | None] = mapped_column(String, nullable=True)   # "iPhone", "Windows · Edge"
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)


class HuntAlert(Base):
    """Someone who wants a hunt's passes pushed to their devices. Opt-in and
    per person: hunts are shared, whose phone buzzes is each one's own call."""

    # Not "hunt_...": that prefix is how a hunt's own table is told apart
    # (db/engine._refuse_unmigrated).
    __tablename__ = "push_hunts"
    __table_args__ = (UniqueConstraint("hunt_id", "user_id", name="uq_push_hunt"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Not a foreign key: goes with its hunt's table (db/hunts.drop).
    hunt_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)


def _default_owner(context) -> int | None:
    """A hunt created without an owner belongs to the admin.

    The same rule the migration applies to v1 hunts, and what keeps internal
    callers that predate ownership (tests, scripts) creating visible hunts.
    """
    return context.connection.execute(
        User.__table__.select().with_only_columns(User.id)
        .order_by(User.is_admin.desc(), User.id).limit(1)
    ).scalar()


class Listing(Base):
    """One thing on offer at one source, shared by every hunt that wants it.

    Fetched, stored and deduplicated once (v3 roadmap §3). What a source knows
    beyond these core fields is in `attributes`; what a hunt concluded about
    the listing is in that hunt's own table (db/hunts.py).
    """

    __tablename__ = "listings"
    __table_args__ = (UniqueConstraint("source", "source_id", name="uq_source_listing"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String, nullable=False)
    source_id: Mapped[str] = mapped_column(String, nullable=False)
    url: Mapped[str] = mapped_column(String, nullable=False)
    first_seen: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)
    last_seen: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)
    status: Mapped[str] = mapped_column(String, nullable=False, default="active")  # active | gone
    title: Mapped[str] = mapped_column(String, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    currency: Mapped[str] = mapped_column(String, nullable=False, default="")
    price_period: Mapped[str] = mapped_column(String, nullable=False, default="once")
    country: Mapped[str | None] = mapped_column(String, nullable=True)
    lat: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    # exact | address | postcode | place -- how far to trust the pin. Dedupe
    # and the noise lookup only mean something at exact/address precision.
    geo_precision: Mapped[str | None] = mapped_column(String, nullable=True)
    postcode: Mapped[str | None] = mapped_column(String, nullable=True)
    place: Mapped[str | None] = mapped_column(String, nullable=True)
    address: Mapped[str | None] = mapped_column(String, nullable=True)
    images: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    attributes: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # Listings that are the same thing on several sources share the id of the
    # one displayed (the richest); NULL for a listing seen on one source only.
    entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)


class ListingVersion(Base):
    """What changed in a listing when it was seen again: only the changed
    fields, as [old, new] (attributes per key). History is normalised results,
    never source payloads (D6)."""

    __tablename__ = "listing_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    listing_id: Mapped[int] = mapped_column(Integer, ForeignKey("listings.id"), nullable=False, index=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)
    changed: Mapped[dict] = mapped_column(JSON, nullable=False)


class Event(Base):
    """new | price | text | gone | back, derived from versions and absences."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    listing_id: Mapped[int] = mapped_column(Integer, ForeignKey("listings.id"), nullable=False, index=True)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)
    type: Mapped[str] = mapped_column(String, nullable=False)
    detail: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class Judgement(Base):
    """One pipeline decision about one listing for one hunt: every output
    column it produced, under the configuration that produced it. Added,
    never overwritten -- re-judging adds another (D6, D10)."""

    __tablename__ = "judgements"
    __table_args__ = (Index("ix_judgements_hunt_listing", "hunt_id", "listing_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Not foreign keys: they go with their hunt's table (db/hunts.drop).
    hunt_id: Mapped[int] = mapped_column(Integer, nullable=False)
    listing_id: Mapped[int] = mapped_column(Integer, nullable=False)
    pipeline_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    model: Mapped[str | None] = mapped_column(String, nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)
    outputs: Mapped[dict] = mapped_column(JSON, nullable=False)
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    # The HuntVersion the hunt was at (db/versions); NULL before versions.
    config_version: Mapped[int | None] = mapped_column(Integer, nullable=True)


class HuntVersion(Base):
    """A hunt's configuration as saved: every change through the API or the
    MCP tools adds one, with what changed, so an evaluation can say which
    configuration judged it and a change can be undone (db/versions)."""

    __tablename__ = "search_item_versions"
    __table_args__ = (Index("ix_search_item_versions_hunt", "hunt_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hunt_id: Mapped[int] = mapped_column(Integer, nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pipeline_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    diff: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    note: Mapped[str | None] = mapped_column(String, nullable=True)


class EvaluationLabel(Base):
    """Whether a listing was actually wanted: good | bad | maybe, set in the
    app or over MCP. Added, never edited; the latest per listing wins."""

    __tablename__ = "evaluation_labels"
    __table_args__ = (Index("ix_labels_hunt_listing", "hunt_id", "listing_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hunt_id: Mapped[int] = mapped_column(Integer, nullable=False)
    listing_id: Mapped[int] = mapped_column(Integer, nullable=False)
    judgement_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    label: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    tags: Mapped[list | None] = mapped_column(JSON, nullable=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source: Mapped[str] = mapped_column(String, nullable=False, default="app")   # app | mcp
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)


class TriageLog(Base):
    """Every triage action a user took on a hunt's listing, with its note
    (shortlist, dismiss, unpass, a board move). History, never edited (D6)."""

    __tablename__ = "triage_log"
    __table_args__ = (Index("ix_triage_hunt_listing", "hunt_id", "listing_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hunt_id: Mapped[int] = mapped_column(Integer, nullable=False)
    listing_id: Mapped[int] = mapped_column(Integer, nullable=False)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now)
    action: Mapped[str] = mapped_column(String, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class SearchItem(Base):
    __tablename__ = "search_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    owner_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True, default=_default_owner
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Everything the hunt runs on (pipeline/config, pipeline/presets): its
    # generators, components, markers, ratings, gates, display; v3 §3.
    config: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    property_criteria: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    platforms: Mapped[list] = mapped_column(JSON, default=["tutti"])
    search_terms_specific_prompt: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )
    search_terms_general_prompt: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )
    search_terms_specific_count: Mapped[int] = mapped_column(Integer, default=50)
    search_terms_general_count: Mapped[int] = mapped_column(Integer, default=50)
    cached_search_terms: Mapped[list | None] = mapped_column(JSON, nullable=True)
    terms_generated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    min_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    min_profit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    min_value_factor: Mapped[float | None] = mapped_column(Float, nullable=True)
    # A pass requirement, not a preference: for anything heavy a listing three
    # cantons away is not a deal at any price. Checked in the prefilter, before
    # the model is called, because distance is known at scrape time -- on a
    # real hunt 54% of listings are beyond 100km, so this is the single
    # cheapest way to stop paying to evaluate them.
    max_distance_km: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Hybrid listings (auction + Sofortkauf) count as buyable, so they survive
    # include_auctions=False -- only pure auctions are dropped.
    include_auctions: Mapped[bool] = mapped_column(Boolean, default=True)
    include_free: Mapped[bool] = mapped_column(Boolean, default=False)
    eval_hint: Mapped[str | None] = mapped_column(Text, nullable=True)
    knowledge_base: Mapped[str | None] = mapped_column(Text, nullable=True)
    custom_filters: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # This hunt's text and vision models (D9); NULL uses the global ones.
    model: Mapped[str | None] = mapped_column(String, nullable=True)
    vision_model: Mapped[str | None] = mapped_column(String, nullable=True)

    # ─── Search-term scoring, per hunt ──────────────────────────
    # These live here rather than in config because the right values depend
    # entirely on how much a *particular* hunt finds, and that varies by an
    # order of magnitude between a narrow hunt and a broad one. A global
    # setting tuned for one is wrong for the other.
    #
    # NULL means "use the shipped default" (scheduler/term_scoring.Tuning), so
    # a slider left untouched reads the default and existing hunts keep working.
    term_decay: Mapped[float | None] = mapped_column(Float, nullable=True)
    term_min_observations: Mapped[int | None] = mapped_column(Integer, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now, onupdate=utc_now
    )


class SearchTermStat(Base):
    """How productive one search term is on one platform.

    Scored per (search_item, platform, term) because a term that works on tutti
    may be worthless on ricardo. The reward is **relevance**, not raw commits:
    scoring commits would promote broad terms that flood the queue with
    irrelevant listings, which is the cost this exists to avoid. Deal quality is
    deliberately excluded — that's a property of the market on a given day,
    whereas relevance is a property of the term.
    """

    __tablename__ = "search_term_stats"
    __table_args__ = (
        UniqueConstraint(
            "search_item_id", "platform", "term", name="uq_term_stat"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    search_item_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("search_items.id", ondelete="CASCADE"), nullable=False
    )
    platform: Mapped[str] = mapped_column(String, nullable=False)
    term: Mapped[str] = mapped_column(String, nullable=False)

    # Exponentially decayed counters. Both decay by the same factor on every
    # observation, so their ratio stays meaningful while old evidence fades.
    decayed_relevant: Mapped[float] = mapped_column(Float, default=0.0)
    decayed_commits: Mapped[float] = mapped_column(Float, default=0.0)
    decayed_runs: Mapped[float] = mapped_column(Float, default=0.0)

    # Raw lifetime totals, kept for display and debugging -- never decayed, so
    # you can always see what a term actually did.
    total_commits: Mapped[int] = mapped_column(Integer, default=0)
    total_relevant: Mapped[int] = mapped_column(Integer, default=0)
    total_evaluated: Mapped[int] = mapped_column(Integer, default=0)

    # Number of times this term has actually been queried. Drives the cold-start
    # guarantee: a term below the minimum is always sampled, so one unlucky run
    # can't bury it.
    observations: Mapped[int] = mapped_column(Integer, default=0)

    # Rolling mean seconds per query for this platform, measured rather than
    # assumed, so the per-platform time budget self-corrects.
    avg_query_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)

    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now
    )


class ActionLog(Base):
    """One connector interaction: what was asked, for whom, and what came back.

    Kept in full for 30 days, then folded into `ActionRollup` (D15). It is
    what the Engine screen shows, and what the scheduler learns each
    connector's time-of-day yield from.
    """

    __tablename__ = "action_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utc_now, index=True)
    connector: Mapped[str] = mapped_column(String, nullable=False)
    # NULL for queries no hunt asked (the mailbox). Not a foreign key: the log
    # outlives deleted hunts.
    hunt_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    action: Mapped[str] = mapped_column(String, nullable=False)   # the query type
    query: Mapped[str | None] = mapped_column(String, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    result: Mapped[str] = mapped_column(String, nullable=False)   # ok | error
    error_class: Mapped[str | None] = mapped_column(String, nullable=True)
    found: Mapped[int] = mapped_column(Integer, default=0)
    new: Mapped[int] = mapped_column(Integer, default=0)
    # The listings this action brought in, as [hunt id, listing id] pairs: a
    # run's details follow them through the pipeline.
    listings: Mapped[list | None] = mapped_column(JSON, nullable=True)


class ActionRollup(Base):
    """A day of one connector's actions for one hunt, kept forever (D15)."""

    __tablename__ = "action_rollups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    day: Mapped[str] = mapped_column(String, nullable=False, index=True)   # YYYY-MM-DD, UTC
    connector: Mapped[str] = mapped_column(String, nullable=False)
    hunt_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actions: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[int] = mapped_column(Integer, default=0)
    found: Mapped[int] = mapped_column(Integer, default=0)
    new: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)


class Prompt(Base):
    __tablename__ = "prompts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    system_prompt: Mapped[str] = mapped_column(Text, nullable=False)
    user_prompt_template: Mapped[str] = mapped_column(Text, nullable=False)
    response_schema: Mapped[dict] = mapped_column(JSON, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Set once the prompt is edited in the UI. Customized prompts are never
    # overwritten by the startup seeding, so user tuning survives restarts.
    customized: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now, onupdate=utc_now
    )


class GeoCache(Base):
    """Answers from the free geo services, keyed by service + rounded point.

    Neighbouring flats share a noise cell, a transit class and a commute, and a
    re-evaluation asks the same questions again. These services are free but
    rate limited, so each answer is fetched once. `value` may be JSON null: a
    known "no data here" is as worth remembering as a hit.
    """

    __tablename__ = "geo_cache"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[dict | list | None] = mapped_column(JSON, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now
    )


class Setting(Base):
    """Key-value settings store for global configuration like enabled shops."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String, primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
