"""Regenerate src/dealcourier/data/swiss_postcodes.csv from GeoNames.

The dataset changes rarely (new PLZ are added a few times a year), so it is
bundled rather than fetched at runtime: scrape cycles stay offline and fast,
and there's no API key or rate limit in the hot path.

Usage:  uv run python scripts/update_postcodes.py

Source:  https://download.geonames.org/export/zip/CH.zip
Licence: Creative Commons Attribution 4.0 (CC BY 4.0)
"""

import collections
import io
import pathlib
import zipfile

import httpx

# Liechtenstein is included: it uses Swiss-format 94xx codes, shares the
# currency and postal system, and shows up in listings on all three sites.
URLS = {
    "CH": "https://download.geonames.org/export/zip/CH.zip",
    "LI": "https://download.geonames.org/export/zip/LI.zip",
}
OUT = pathlib.Path(__file__).parent.parent / "src" / "dealcourier" / "data" / "swiss_postcodes.csv"


def main() -> None:
    lines: list[str] = []
    for code, url in URLS.items():
        print(f"Downloading {url} ...")
        response = httpx.get(url, timeout=60, follow_redirects=True)
        response.raise_for_status()
        member = zipfile.ZipFile(io.BytesIO(response.content)).read(f"{code}.txt")
        rows = member.decode("utf-8").strip().split("\n")
        print(f"  {code}: {len(rows)} rows")
        lines.extend(rows)
    text = "\n".join(lines)

    # GeoNames postal format is tab-separated:
    # country, postal_code, place, admin1, admin1_code, admin2, admin2_code,
    # admin3, admin3_code, lat, lon, accuracy
    by_plz: dict[str, dict] = collections.OrderedDict()
    skipped = 0
    for line in text.strip().split("\n"):
        fields = line.split("\t")
        if len(fields) < 11:
            skipped += 1
            continue
        plz, place, lat, lon = (
            fields[1].strip(), fields[2].strip(), fields[9].strip(), fields[10].strip()
        )
        if not (plz.isdigit() and len(plz) == 4) or not lat or not lon:
            skipped += 1
            continue
        entry = by_plz.setdefault(plz, {"places": [], "lats": [], "lons": []})
        entry["places"].append(place)
        entry["lats"].append(float(lat))
        entry["lons"].append(float(lon))

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("# Swiss postal codes with coordinates.\n")
        fh.write("# Source: GeoNames — " + ", ".join(URLS.values()) + "\n")
        fh.write("# Licence: Creative Commons Attribution 4.0 (CC BY 4.0)\n")
        fh.write("# Regenerate with: python scripts/update_postcodes.py\n")
        fh.write("plz,lat,lon,place\n")
        for plz, entry in sorted(by_plz.items()):
            # A PLZ can appear several times (post-office variants of one
            # town); average so the point lands mid-area.
            lat = sum(entry["lats"]) / len(entry["lats"])
            lon = sum(entry["lons"]) / len(entry["lons"])
            # Shortest name is usually the base town ("Aarau", not "Aarau 1").
            place = min(entry["places"], key=len).replace(",", " ")
            fh.write(f"{plz},{lat:.4f},{lon:.4f},{place}\n")

    print(f"Wrote {OUT} — {len(by_plz)} postcodes, {skipped} rows skipped")


if __name__ == "__main__":
    main()
