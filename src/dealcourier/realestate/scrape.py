"""Property hunts' queries: their areas, and the Flatfox premium re-check.

The scheduler asks a source about one of a hunt's areas at a time and hands
the answer to intake, which stores it, matches it to every hunt whose areas
contain it and queues it for evaluation -- the same path as the goods
marketplaces.
"""

import logging

from sqlalchemy import select

from dealcourier.connectors import Query
from dealcourier.db import hunts
from dealcourier.db.models import Listing, SearchItem
from dealcourier.pipeline.config import Criteria

logger = logging.getLogger("dealcourier.realestate.scrape")


def area_query(area, criteria: Criteria, known_ids: set) -> Query:
    """An `area` query for a hunt's search area and criteria."""
    return Query("area",
                 {"label": area.label, "lat": area.lat, "lon": area.lon,
                  "radius_km": area.radius_km, "realadvisor_slug": area.realadvisor_slug},
                 {"offer_type": criteria.offer_type, "categories": list(criteria.categories),
                  "price_max": criteria.price_max, "known_ids": known_ids})


def known_ids(session, hunt_id: int, source: str) -> set[str]:
    """What this hunt already has from a source. Sources skip these, so a
    flat another hunt found is still fetched once for this one."""
    t = hunts.table(session.connection(), hunt_id)
    return set(session.scalars(select(Listing.source_id).join(t, t.c.listing_id == Listing.id)
                               .where(Listing.source == source)))


def release_priority(session) -> list[tuple[int, int]]:
    """Flatfox listings rejected as premium-only whose period has now ended.

    They are reset to unjudged and their (hunt, listing) pairs returned for
    the evaluation queue, so a flat that was only premium-contactable last
    week is judged and alerted the moment anyone can contact the advertiser.
    """
    from dealcourier.connectors.flatfox import priority_active
    from dealcourier.pipeline.rules import PRIORITY_REASON

    released = []
    for hunt_id in session.scalars(select(SearchItem.id).where(SearchItem.property_criteria.is_not(None))):
        t = hunts.table(session.connection(), hunt_id)
        rows = session.execute(
            select(Listing.id, Listing.attributes).join(t, t.c.listing_id == Listing.id).where(
                Listing.source == "flatfox", t.c.state == "rejected",
                t.c.reject_reason.like(f"{PRIORITY_REASON}%"))).all()
        for listing_id, attributes in rows:
            if not priority_active((attributes or {}).get("priority_until")):
                hunts.set_values(session, hunt_id, listing_id, state="new", reject_reason=None,
                                  rejected_by=None)
                released.append((hunt_id, listing_id))
    if released:
        session.commit()
        logger.info(f"flatfox: {len(released)} listing(s) left the premium-only period")
    return released
