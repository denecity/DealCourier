"""Recompute distance_km for every stored listing.

Existing rows keep whatever the old ~445-entry lookup produced, including the
guessed values (PLZ 6430 Schwyz was recorded as 156 km instead of 39 km,
because the numeric fallback substituted a 6xxx code in Ticino). New listings
get correct distances automatically; this backfills the ones already stored.

Also use it after changing `home_postcode`, since every stored distance is
measured from the old origin.

Usage:
    uv run python scripts/recompute_distances.py --dry-run   # report only
    uv run python scripts/recompute_distances.py             # apply
"""

import argparse
import sys

from sqlalchemy import select

from dealcourier.config import load_config
from dealcourier.db.engine import get_session, init_db
from dealcourier.db.models import Listing
from dealcourier.distance import distance_km, get_origin


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would change without writing")
    args = parser.parse_args()

    cfg = load_config()
    init_db(cfg.database_path)

    origin = get_origin()
    print(f"Origin: home_postcode={cfg.home_postcode!r} -> {origin}")

    session = get_session()
    try:
        listings = session.execute(select(Listing)).scalars().all()
        changed = big_changes = cleared = 0
        worst: list[tuple[float, str, str, float | None, float | None]] = []

        for listing in listings:
            new = distance_km(listing.postcode, listing.location)
            old = listing.distance_km
            if new == old:
                continue
            changed += 1
            if old is not None and new is None:
                # Was a guess for a location we can't actually resolve.
                cleared += 1
            elif old is not None and new is not None:
                delta = abs(new - old)
                worst.append((delta, str(listing.postcode), str(listing.location), old, new))
                if delta > 20:
                    big_changes += 1
            if not args.dry_run:
                listing.distance_km = new

        if not args.dry_run:
            session.commit()

        print(f"\nlistings           : {len(listings)}")
        print(f"distances changed  : {changed}")
        print(f"  off by >20 km    : {big_changes}")
        print(f"  cleared to NULL  : {cleared}  (foreign/unknown location, was a guess)")

        worst.sort(reverse=True)
        if worst:
            print("\nlargest corrections:")
            for delta, plz, place, old, new in worst[:10]:
                print(f"  {plz} {place[:22]:<22} {old:>7} km -> {new:>6} km  (was off by {delta:.1f})")

        print("\nDRY RUN — nothing written." if args.dry_run else "\nWritten.")
        return 0
    finally:
        session.close()


if __name__ == "__main__":
    sys.exit(main())
