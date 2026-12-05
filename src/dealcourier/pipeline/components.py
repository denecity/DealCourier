"""The deterministic components: place, location report, travel, market, alerts.

Location data comes through the geo layer, so what fills in depends on the
providers covering the listing's country; nothing here knows a country.
"""

import re
import unicodedata

from dealcourier import pipeline
from dealcourier.config import get_config
from dealcourier.geo import haversine_km
from dealcourier.pipeline import Component
from dealcourier.realestate import location, market
from dealcourier.timeutil import utc_now


class Geocode(Component):
    """The listing's distance from the owner's home. Intake has already
    located it (intake.locate), from the best evidence its source gave."""

    name = "geocode"
    requires = {"lat", "lon"}
    produces = {"distance_km": "float"}

    def run(self, item, ctx):
        if item.distance_km is None and item.lat is not None and ctx.home:
            item.distance_km = round(haversine_km(*ctx.home, item.lat, item.lon), 1)
        return item


class LocationReport(Component):
    """What living at this point is like: noise, transit class, building,
    stops, amenities. Built once; the free services behind it are cached."""

    name = "location_report"
    requires = {"lat", "lon"}
    produces = {"geo_report": "json"}
    cost = "api"

    def run(self, item, ctx):
        if item.geo_report is None and item.lat is not None and get_config().geo_lookups_enabled:
            item.geo_report = location.build_report(item.lat, item.lon, item.geo_precision,
                                                    home=ctx.home, country=item.country)
        return item


def minutes_column(label: str) -> str:
    """"ETH Hönggerberg" -> "eth_honggerberg_min"."""
    ascii_label = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode().lower()
    return f"{re.sub(r'[^a-z0-9]+', '_', ascii_label).strip('_') or 'place'}_min"


class Travel(Component):
    """Minutes by transit to each of the hunt's places: a column per place,
    and the trips in the location report, where the limits are checked."""

    name = "travel"
    requires = {"geo_report"}       # after the location report, where a hunt has one
    produces = {"geo_report": "json"}
    cost = "api"

    def columns(self, ctx):
        anchors = ctx.criteria.anchors if ctx.criteria else []
        return {**self.produces, **{minutes_column(a.label): "float" for a in anchors}}

    def run(self, item, ctx):
        if item.lat is None or not get_config().geo_lookups_enabled:
            return item
        report = item.geo_report or {}
        trips = report.get("commutes")
        if trips is None:
            trips = location.commutes(item.lat, item.lon, ctx.criteria.anchors, item.country)
            item.geo_report = {**report, "commutes": trips}
        columns = self.columns(ctx)
        for trip in trips:   # a stored report may name a place since renamed
            if minutes_column(trip["label"]) in columns:
                setattr(item, minutes_column(trip["label"]), trip.get("minutes"))
        return item


class Comparables(Component):
    """Local market comparables from what has already been stored."""

    name = "comparables"
    requires = {"lat", "lon"}
    produces = {"market": "json", "market_median": "float", "market_percentile": "float",
                "expected_price": "int"}

    def run(self, item, ctx):
        found = market.comparables(ctx.session, item)
        item.market = found
        item.market_median = found.get("median_per_m2")
        item.market_percentile = found.get("percentile")
        item.expected_price = found.get("expected_price")
        return item


class Route(Component):
    """Alert the moment a listing passes: reacting first is the point."""

    name = "route"
    requires = {"state"}
    produces = {"notified_at": "datetime"}
    final = True

    def run(self, item, ctx):
        from dealcourier.notifications import push

        if (item.state == "passed" and item.notified_at is None
                and (ctx.hunt.id, item.id) not in pipeline.quiet and push.send_listing_notification(item)):
            item.notified_at = utc_now()
        return item
