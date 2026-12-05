"""Presets: ready-made hunt configurations (D4).

A preset only pre-fills a hunt. Once created, a hunt is its configuration --
which generators ask for listings, which components judge them, its markers
and ratings -- and nothing reads which preset it came from except the UI's
label. "Describe a hunt" (ai/generation) starts from one and fills in the rest.
"""

import copy

def _markers(sources, rows):
    return [{"name": n, "type": t, "question": q, "sources": list(sources)} for n, t, q in rows]


# Facts portals often leave out and the text often states.
FACT_MARKERS = _markers(["listing", "text"], [
    ("rooms", "number", "Number of rooms, as the listing counts them (e.g. 3.5)."),
    ("living_area_m2", "number", "Living area in m²."),
    ("floor", "number", "Floor the home is on (0 = ground floor)."),
    ("available_from", "text", "When it is available (date or text)."),
    ("address", "text", "Street and number, if stated."),
])
# What the photos of a home show.
PHOTO_MARKERS = _markers(["photos"], [
    ("condition", "number", "Overall state of repair, 1-5, where 3 is an ordinary, maintained "
                            "rental. Look for worn surfaces, damp or mould, old appliances."),
    ("renovation", "text", "Renovation state, e.g. 'new build', 'renovated recently', 'original 1970s'."),
    ("kitchen", "number", "Kitchen, 1-5."),
    ("bathroom", "number", "Bathroom, 1-5."),
    ("light", "number", "Natural light, 1-5; dark rooms or a wall right outside the window score low."),
    ("outlook", "text", "What is visible from the windows."),
    ("outdoor_space", "text", "Balcony, terrace or garden, and its rough size."),
    ("flooring", "text", "Flooring in the living rooms: parquet, tiles, laminate, carpet."),
    ("red_flags", "text", "Specific visible problems (damage, construction, a busy road), "
                          "separated by semicolons."),
    ("staged_or_render", "yes/no", "Are these renders, virtual staging or stock photos rather "
                                   "than the real place?"),
])
JOB_MARKERS = _markers(["text"], [
    ("salary", "number", "Gross yearly salary in the listing's currency, if stated (a range: its middle)."),
    ("workload_pct", "number", "Workload in percent; 100 is full time (a range: its upper end)."),
    ("remote", "choice", "How much of the work can be done remotely."),
    ("contract", "choice", "The kind of contract."),
    ("languages", "text", "Languages the role requires."),
])
JOB_MARKERS[2]["choices"] = ["none", "partly", "fully"]
JOB_MARKERS[3]["choices"] = ["permanent", "fixed-term", "internship", "freelance"]

# What the judge rates besides `overall` (D8; decide weights them). Never the
# price: the judge does not see it, and value for money is the fair value
# against the price (value_factor), worked out after.
FLAT_RATINGS = [
    {"name": "location", "question": "the location for them: commutes to their places, transit, noise, surroundings"},
    {"name": "home", "question": "the home itself: condition, light, layout, floor and features"},
]
ITEM_RATINGS = [
    {"name": "match", "question": "how well it fits what they are hunting for"},
    {"name": "condition", "question": "condition and completeness, as far as the listing shows"},
]
JOB_RATINGS = [
    {"name": "match", "question": "how well the role fits what they are looking for: field, level, skills"},
    {"name": "conditions", "question": "pay, workload, contract and employer, as far as the ad shows"},
]

# Generators (v3 §4) say how listings are asked for: "areas" by place (area
# queries, alert emails), "terms" by a search-term pool (text queries).
PRESETS = {
    "flat": {
        "label": "Flat or house",
        "about": "Found by place, judged on location, travel times, price per m² and photos.",
        "fields": {"platforms": ["flatfox", "immostreet", "realadvisor", "immobilier", "tutti"],
                   "property_criteria": {"offer_type": "rent", "categories": ["apartment"]}},
        "config": {"generators": ["areas"],
                   "components": ["geocode", "rules", "comparables", "location_report", "travel",
                                  "location_rules", "ai_extract", "marker_rules", "photo_markers",
                                  "ai_judge", "decide", "route"],
                   "markers": FACT_MARKERS + PHOTO_MARKERS, "ratings": FLAT_RATINGS},
    },
    "item": {
        "label": "Second-hand item",
        "about": "Found by search terms on marketplaces and priced against its fair value.",
        "fields": {"platforms": ["tutti"]},
        "config": {"generators": ["terms"],
                   "components": ["geocode", "rules", "ai_extract", "marker_rules", "ai_judge",
                                  "decide", "route"],
                   "markers": [], "ratings": ITEM_RATINGS},
    },
    "job": {
        "label": "Job",
        "about": "Found by search terms, judged on fit and conditions, with travel times to your places.",
        # Job ads carry no price, and classifieds are the only job sources
        # with a connector so far.
        "fields": {"platforms": ["tutti", "anibis"], "include_free": True,
                   "property_criteria": {"anchors": []}},
        "config": {"generators": ["terms"],
                   "components": ["geocode", "rules", "travel", "location_rules", "ai_extract",
                                  "marker_rules", "ai_judge", "decide", "route"],
                   "markers": JOB_MARKERS, "ratings": JOB_RATINGS},
    },
}


def listing() -> list[dict]:
    return [{"name": k, "label": p["label"], "about": p["about"],
             "markers": [m["name"] for m in p["config"]["markers"]]} for k, p in PRESETS.items()]


def sources(generators: list[str]) -> list[str]:
    """The sources that can answer these generators."""
    from dealcourier.settings import GOODS_PLATFORMS, PROPERTY_PLATFORMS

    by = {"areas": PROPERTY_PLATFORMS, "terms": GOODS_PLATFORMS}
    return list(dict.fromkeys(s for g in generators for s in by.get(g, [])))


def preset(name: str | None) -> tuple[str, dict]:
    """(name, a copy of its fields and config); an unknown name is "item"."""
    name = name if name in PRESETS else "item"
    return name, copy.deepcopy(PRESETS[name])


def filter_markers(markers: list[dict], questions: list[str] | None, photos: bool) -> list[dict]:
    """Yes/no filter questions (the MCP tools' `custom_filters`) as required
    markers `filter_1..n`, replacing the previous ones."""
    kept = [m for m in markers if not str(m.get("name", "")).startswith("filter_")]
    return [{"name": f"filter_{i}", "type": "yes/no", "question": q, "require": True,
             "sources": ["text"] + (["photos"] if photos else [])}
            for i, q in enumerate(questions or [], 1)] + kept


def fill(hunt) -> None:
    """A hunt inserted without a configuration (not through the API, which
    always writes one) runs on its preset's: a flat with places, else an item."""
    config = dict(hunt.config or {})
    if "generators" not in config:
        name, p = preset("flat" if hunt.property_criteria is not None else "item")
        hunt.config = {**p["config"], "preset": name, **config}
