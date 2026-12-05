"""Regenerate the bundled GeoNames postcode tables (src/dealcourier/data/postcodes).

Bundled countries keep scrapes offline and fast; any other country is fetched
by the app itself the first time a listing or place there needs it (into the
data directory, see dealcourier.geo.world).

Usage:  uv run python scripts/update_postcodes.py [CC ...]     (default: the bundled ones)

Source:  https://download.geonames.org/export/zip/
Licence: Creative Commons Attribution 4.0 (CC BY 4.0)
"""

import sys

from dealcourier.geo import world


def main() -> None:
    countries = [c.upper() for c in sys.argv[1:]] or [p.stem for p in world.BUNDLED.glob("*.csv")]
    for cc in countries:
        path = world.download_postcodes(cc, world.BUNDLED)
        print(f"{cc}: {path or 'download failed'}")


if __name__ == "__main__":
    main()
