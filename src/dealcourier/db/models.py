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
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from dealcourier.timeutil import utc_now


class Base(DeclarativeBase):
    pass


# Python None stored as SQL NULL rather than the JSON text 'null'. Matters for
# `property_details`, whose NULL-ness is what separates goods from homes in
# queries: a JSON 'null' would slip past `IS NULL` and turn up in both views.
NullableJSON = JSON(none_as_null=True)


class Listing(Base):
    __tablename__ = "listings"
    __table_args__ = (
        UniqueConstraint("platform", "platform_id", name="uq_platform_listing"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    platform: Mapped[str] = mapped_column(String, nullable=False)
    platform_id: Mapped[str] = mapped_column(String, nullable=False)
    search_item_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("search_items.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    category: Mapped[str | None] = mapped_column(String, nullable=True)
    price: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String, default="CHF")
    url: Mapped[str] = mapped_column(String, nullable=False)
    image_url: Mapped[str | None] = mapped_column(String, nullable=True)
    search_term: Mapped[str | None] = mapped_column(String, nullable=True)
    seller_name: Mapped[str | None] = mapped_column(String, nullable=True)
    postcode: Mapped[str | None] = mapped_column(String, nullable=True)
    location: Mapped[str | None] = mapped_column(String, nullable=True)
    shipping_cost: Mapped[float] = mapped_column(Float, default=0.0)
    distance_km: Mapped[float | None] = mapped_column(Float, nullable=True)
    listed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # auction_end_at is set whenever the listing has an auction component;
    # has_buy_now is set whenever it can be bought outright. A listing can be
    # both (Ricardo "Auktion + Sofortkauf"), so the two are independent:
    #   end_at + not buy_now -> pure auction
    #   end_at + buy_now     -> hybrid, purchasable now, auction also running
    #   no end_at + buy_now  -> plain fixed-price listing / classified
    auction_end_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    has_buy_now: Mapped[bool] = mapped_column(Boolean, default=True)
    scraped_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now
    )

    # AI evaluation
    evaluated: Mapped[bool] = mapped_column(Boolean, default=False)
    # Is this the category of product the search item is hunting? Deliberately
    # separate from passed_filters, which ANDs relevance together with price,
    # profit and value-factor thresholds. Relevance is a property of the search
    # *term*; deal quality is a property of the market on a given day, so the
    # term scorer needs this one and not the other.
    # None = never evaluated (prefiltered listings never reach the model).
    is_relevant: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    relevance_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    eval_reasoning: Mapped[str | None] = mapped_column(Text, nullable=True)
    estimated_value: Mapped[int | None] = mapped_column(Integer, nullable=True)
    value_factor: Mapped[float | None] = mapped_column(Float, nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    components: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    component_values: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    filter_results: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # Outcome
    passed_filters: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Triage, by a human. Two booleans rather than one tri-state because they
    # are not opposites: dismissing something already shortlisted is a real
    # sequence, and "neither" is where everything starts.
    shortlisted: Mapped[bool] = mapped_column(Boolean, default=False)
    shortlisted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # When, not just whether: a listing the model filtered out and one you threw
    # out yourself are different things, and the Deals verdict filter treats
    # "dismissed" as its own state.
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # You overruled the model: it passed, you say it should not have. Kept
    # apart from dismissed_at because the two answer different questions --
    # dismissing hides a listing from the queue, unpassing corrects the verdict
    # (passed_filters goes False) while the listing stays visible and stored.
    # The timestamp is what tells "you unpassed it" from "the model failed it",
    # and what makes it reversible.
    unpassed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notified: Mapped[bool] = mapped_column(Boolean, default=False)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # ─── Property listings ──────────────────────────────────────
    # NULL throughout for goods. See docs/real-estate-spec.md: a flat is judged
    # mostly on where it is and what the photos show, neither of which is in
    # the text the goods evaluator reads.
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    # exact | address | place | postcode -- how far to trust the pin. Dedupe
    # and the noise lookup only mean something at exact/address precision.
    geo_precision: Mapped[str | None] = mapped_column(String, nullable=True)
    rooms: Mapped[float | None] = mapped_column(Float, nullable=True)
    living_area_m2: Mapped[float | None] = mapped_column(Float, nullable=True)
    image_urls: Mapped[list | None] = mapped_column(NullableJSON, nullable=True)
    property_details: Mapped[dict | None] = mapped_column(NullableJSON, nullable=True)
    geo_report: Mapped[dict | None] = mapped_column(NullableJSON, nullable=True)
    market: Mapped[dict | None] = mapped_column(NullableJSON, nullable=True)
    image_analysis: Mapped[dict | None] = mapped_column(NullableJSON, nullable=True)
    image_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    # 0-100 overall attractiveness from the property evaluator.
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The same flat seen earlier on another source. Never evaluated or alerted;
    # the original is the one you triage.
    duplicate_of_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("listings.id", ondelete="SET NULL"), nullable=True
    )

    search_item: Mapped["SearchItem | None"] = relationship(back_populates="listings")

    @property
    def is_property(self) -> bool:
        return self.property_details is not None


class SearchItem(Base):
    __tablename__ = "search_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # "goods" hunts search by generated keyword terms; "property" hunts search
    # by place + criteria and ignore the whole term machinery. See
    # docs/real-estate-spec.md for the criteria shape.
    kind: Mapped[str] = mapped_column(String, default="goods")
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
    term_exploration_share: Mapped[float | None] = mapped_column(Float, nullable=True)
    term_tail_min_yield: Mapped[float | None] = mapped_column(Float, nullable=True)
    term_min_runs_before_trimming: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )

    # Route this hunt's alerts to its own Discord channel. NULL (the default)
    # falls back to the global webhook, so an existing setup keeps working and
    # only hunts you deliberately split get their own channel.
    discord_webhook_url: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now, onupdate=utc_now
    )

    listings: Mapped[list["Listing"]] = relationship(back_populates="search_item")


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


class Product(Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    category: Mapped[str | None] = mapped_column(String, nullable=True)
    properties: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    estimated_value: Mapped[int] = mapped_column(Integer, nullable=False)
    value_trend: Mapped[float | None] = mapped_column(Float, nullable=True)
    sample_count: Mapped[int] = mapped_column(Integer, default=1)
    last_updated: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now
    )


class ScrapeRun(Base):
    __tablename__ = "scrape_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String, default="running")
    search_item_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("search_items.id", ondelete="SET NULL"), nullable=True
    )
    listings_found: Mapped[int] = mapped_column(Integer, default=0)
    listings_new: Mapped[int] = mapped_column(Integer, default=0)
    listings_evaluated: Mapped[int] = mapped_column(Integer, default=0)
    listings_passed: Mapped[int] = mapped_column(Integer, default=0)
    notifications_sent: Mapped[int] = mapped_column(Integer, default=0)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class ScrapeRunPlatform(Base):
    """What one marketplace contributed to one scrape run.

    Split out of `ScrapeRun` because its counters are sums across every
    platform, which hides the thing worth seeing: a run that found 400 listings
    is a different story if 390 came from anibis at a 0.1% hit rate than if they
    were spread evenly. Also records the wall-clock each platform took, which is
    what the per-platform time budget is tuned against.
    """

    __tablename__ = "scrape_run_platforms"
    __table_args__ = (
        UniqueConstraint("scrape_run_id", "platform", name="uq_run_platform"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scrape_run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("scrape_runs.id", ondelete="CASCADE"), nullable=False
    )
    platform: Mapped[str] = mapped_column(String, nullable=False)
    terms_queried: Mapped[int] = mapped_column(Integer, default=0)
    terms_available: Mapped[int] = mapped_column(Integer, default=0)
    listings_found: Mapped[int] = mapped_column(Integer, default=0)
    listings_new: Mapped[int] = mapped_column(Integer, default=0)
    listings_relevant: Mapped[int] = mapped_column(Integer, default=0)
    listings_passed: Mapped[int] = mapped_column(Integer, default=0)
    seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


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
