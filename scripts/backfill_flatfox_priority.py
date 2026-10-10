"""Mark stored Flatfox listings that are still premium-only.

Listings stored before the scraper learned about Flatfox Priority do not have
`priority_until` in their details. This fetches it for them (40 per request,
at the Flatfox delay) and rejects the ones still in their premium period with
the same reason the evaluator uses, so the scrape cycle re-judges them
automatically once the period ends.

    uv run python scripts/backfill_flatfox_priority.py --dry-run
    uv run python scripts/backfill_flatfox_priority.py
"""

import argparse
import time

import httpx
from sqlalchemy import select

from dealcourier.config import load_config
from dealcourier.db.engine import get_session, init_db
from dealcourier.db.models import Listing
from dealcourier.realestate.criteria import PRIORITY_REASON
from dealcourier.realestate.sources.flatfox import BASE, DETAIL_BATCH, priority_active


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="report only, change nothing")
    args = parser.parse_args()

    cfg = load_config()
    init_db(cfg.database_path)
    session = get_session()
    listings = [
        l for l in session.execute(select(Listing).where(Listing.platform == "flatfox")).scalars()
        if "priority_until" not in (l.property_details or {})
    ]
    print(f"{len(listings)} Flatfox listing(s) without priority information")

    by_pk = {l.platform_id: l for l in listings}
    pks = list(by_pk)
    found = active = was_passed = 0
    with httpx.Client(timeout=30, headers={"Accept": "application/json"}) as client:
        for start in range(0, len(pks), DETAIL_BATCH):
            batch = pks[start:start + DETAIL_BATCH]
            params = [("pk", pk) for pk in batch] + [("limit", len(batch))]
            response = client.get(f"{BASE}/api/v1/public-listing/", params=params)
            response.raise_for_status()
            for record in response.json().get("results") or []:
                listing = by_pk.get(str(record.get("pk")))
                if listing is None:
                    continue
                found += 1
                until = record.get("flatfox_priority_exclusive_until") or None
                details = dict(listing.property_details or {})
                details["priority_until"] = until
                listing.property_details = details
                if priority_active(until) and listing.duplicate_of_id is None:
                    active += 1
                    was_passed += bool(listing.passed_filters)
                    listing.evaluated = True
                    listing.passed_filters = False
                    listing.eval_reasoning = f"Prefiltered: {PRIORITY_REASON} until {until[:10]}"
            time.sleep(cfg.flatfox_delay_seconds)

    print(f"{found} still on Flatfox; {active} premium-only right now "
          f"({was_passed} of them had passed)")
    if args.dry_run:
        session.rollback()
        print("Dry run: nothing changed.")
    else:
        session.commit()
        print("Saved. They are re-judged automatically when their period ends.")
    session.close()


if __name__ == "__main__":
    main()
