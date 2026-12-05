"""The AI components: what a model reads out of a listing and thinks of it.

The same three run for every hunt; what they ask comes from its configuration
(pipeline/config). `ai_extract` decides relevance and answers the hunt's
markers from the text, the cheap call that gates before anything dearer is
paid for. `photo_markers` fingerprints the cover photo and answers the photo
markers, plus whatever the text left open. `ai_judge` sees everything known
by then and gives the fair value and a rating per criterion (D8), without
ever seeing the asking price: a valuation that knows the price anchors on it,
and an unbiased one set against the price is what finds a deal (value_factor).

Every prompt gets the same facts block, built from whatever the listing's
source knew, so no component knows what kind of thing is being hunted.
"""

import logging

from dealcourier import intake
from dealcourier.ai.client import single_message, vision_message
from dealcourier.ai.prompts import get_prompt, render_prompt
from dealcourier.config import get_config
from dealcourier.db.models import Listing
from dealcourier.pipeline import Component
from dealcourier.pipeline.config import ALERT_GUARANTEES, MARKER_TYPES
from dealcourier.pipeline.rules import reject
from dealcourier.realestate import images, location, market

logger = logging.getLogger("dealcourier.pipeline.ai")

DESCRIPTION_LIMIT = 4000
# Bookkeeping attributes, not facts worth a model's attention.
INTERNAL = {"thumbnail", "image_hash", "guaranteed", "from_email", "via", "seller", "smg_id",
            "priority_until"}
PERIODS = {"month": " per month", "year": " per year", "hour": " per hour"}


def with_knowledge(system: str, knowledge_base: str | None) -> str:
    # The knowledge base opens the system prompt so it sits in the stable
    # prefix of every request for this hunt: backends with automatic prefix
    # caching serve it at the cheap cache-hit rate, for both text calls.
    if not knowledge_base:
        return system
    return f"<knowledge_base>\n{knowledge_base.strip()}\n</knowledge_base>\n\n{system}"


def ask(prompt_name: str, model: str, knowledge_base: str | None = None, photos=None,
        **values) -> dict | None:
    prompt = get_prompt(prompt_name)
    if prompt is None:
        logger.error(f"{prompt_name} prompt not found")
        return None
    system = with_knowledge(prompt.system_prompt, knowledge_base)
    user = render_prompt(prompt.user_prompt_template, **values)
    data = (vision_message(system, user, photos, model) if photos
            else single_message(system=system, user_content=user, model=model))
    return data if isinstance(data, dict) else None


def _show(value) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return ", ".join(map(str, value))
    return f"{value:g}" if isinstance(value, float) else str(value)


def facts_text(item, priced: bool = True) -> str:
    """The listing's facts; `priced=False` leaves out everything that tells
    the asking price (attributes named price* or rent* carry it)."""
    a = item.attributes or {}
    lines = [f"Title: {item.title}"]
    if priced:
        lines.append(f"Price: {item.price} {item.currency}{PERIODS.get(item.price_period, '')}"
                     if item.price else "Price: none given")
    lines += [f"{k.replace('_', ' ').capitalize()}: {_show(v)}" for k, v in a.items()
              if k not in INTERNAL and v not in (None, "", [])
              and (priced or not k.startswith(("price", "rent")))]
    place = ", ".join(x for x in (item.address, item.postcode, item.place) if x)
    if place:
        lines.append(f"Place: {place}")
    source = item.source + (f" (via {a['via']})" if a.get("via") and a["via"] != item.source else "")
    lines.append(f"Source: {source}" + (f", advertiser {a['seller']}" if a.get("seller") else ""))
    if item.price_history and priced:
        lines.append("Price history: " + ", ".join(
            f"{h['price']} {item.currency} until {h['until']}" for h in item.price_history))
    if a.get("guaranteed"):
        lines.append("Guaranteed by the portal alert's filters: "
                     + ", ".join(ALERT_GUARANTEES.get(g, g) for g in a["guaranteed"]))
    if a.get("from_email"):
        lines.append("Note: imported from an alert email -- there is no ad text, at most one "
                     "photo, and no feature list. Missing information is not evidence against "
                     "it; lower confidence instead.")
    return "\n".join(lines)


def wants(ctx, currency: str, budget: bool = True) -> str:
    """The hunt's place criteria in a sentence ("" for a hunt without places)."""
    c = ctx.criteria
    if c is None:
        return ""
    # Offer and kind of home only mean something to a hunt searching places.
    parts = [f"{c.offer_type} {'/'.join(c.categories)}"] if c.areas else []
    if c.rooms_min is not None or c.rooms_max is not None:
        low = f"{c.rooms_min:g}" if c.rooms_min is not None else "any"
        high = f"{c.rooms_max:g}" if c.rooms_max is not None else "any"
        parts.append(f"{low} to {high} rooms")
    if c.price_max and budget:
        parts.append(f"at most {c.price_max} {currency}")
    if c.area_min:
        parts.append(f"at least {c.area_min:g} m²")
    if c.areas:
        parts.append("in " + ", ".join(f"{a.label} (+{a.radius_km:g} km)" for a in c.areas))
    text = "Wants: " + ", ".join(parts) + "." if parts else ""
    if c.anchors:
        text += " Places that matter: " + ", ".join(
            a.label + (f" (at most {a.max_minutes:g} min)" if a.max_minutes else "")
            for a in c.anchors) + "."
    return text.strip()


def _common(item, ctx, priced: bool = True) -> dict:
    return {"hunting_for": ctx.hunt.name, "wants": wants(ctx, item.currency, priced),
            "facts": facts_text(item, priced),
            "description": (item.text or "(no text)")[:DESCRIPTION_LIMIT]}


# ─── Markers ─────────────────────────────────────────────────────────

def _kind(m: dict) -> str:
    return {"yes/no": "true or false", "number": "a number", "text": "short text",
            "choice": "one of: " + ", ".join(m["choices"])}[m["type"]]


def _asked(markers: list[dict]) -> list[dict]:
    return [{**m, "kind": _kind(m)} for m in markers]


def coerce(m: dict, value):
    """The model's answer as the marker's type, or None."""
    if isinstance(value, list):
        value = "; ".join(map(str, value))
    if value in (None, ""):
        return None
    if m["type"] == "yes/no":
        return value if isinstance(value, bool) else {"true": True, "yes": True, "false": False,
                                                      "no": False}.get(str(value).lower())
    if m["type"] == "number":
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    if m["type"] == "choice":
        return str(value) if str(value) in m["choices"] else None
    return str(value)[:500]


def known(item, m: dict):
    """A listing fact's current value (listing fields first, then attributes)."""
    return getattr(item, m["name"])


def record(item, m: dict, value, reason: str | None, answers: dict) -> None:
    if "listing" in m["sources"]:
        if value is not None:   # a fact about the listing itself: every hunt benefits
            item.add_facts(**{m["name"]: value})
        return
    setattr(item, m["name"], value)   # None too: a re-judge must not keep an old answer
    if m["type"] == "yes/no" and value is not None:
        # Question kept with its answer: the detail view shows both, and the
        # question can change after the listing was judged.
        answers[m["name"]] = {"question": m["question"], "passed": value, "reason": reason or ""}


def _own(ctx, source: str) -> dict[str, str]:
    return {m["name"]: MARKER_TYPES[m["type"]] for m in ctx.markers
            if source in m["sources"] and "listing" not in m["sources"]}


class Extract(Component):
    name = "ai_extract"
    produces = {"is_relevant": "bool", "relevance_reason": "text", "filter_results": "json"}
    cost = "ai"

    def columns(self, ctx):
        return {**self.produces, **_own(ctx, "alert"), **_own(ctx, "text")}

    def run(self, item, ctx):
        answers, asked = {}, []
        guaranteed = (item.attributes or {}).get("guaranteed") or []
        for m in ctx.markers:
            if "listing" in m["sources"] and known(item, m) not in (None, ""):
                continue
            if "alert" in m["sources"] and m["name"] in guaranteed:
                # An alert email has no text to answer from; the portal vouched for it.
                record(item, m, True, "guaranteed by the alert's filters", answers)
            elif "text" in m["sources"]:
                asked.append(m)
        data = ask("listing_extract", ctx.model, ctx.hunt.knowledge_base,
                   markers=_asked(asked), **_common(item, ctx))
        if data is None:
            logger.warning(f"Extraction failed for listing {item.id}")
            return None
        relevant = data.get("is_relevant")
        item.is_relevant = bool(relevant) if relevant is not None else None
        item.relevance_reason = str(data.get("relevance_reason") or "")[:200] or None
        got = data.get("answers") if isinstance(data.get("answers"), dict) else {}
        for m in asked:
            entry = got.get(m["name"])
            entry = entry if isinstance(entry, dict) else {"value": entry}
            record(item, m, coerce(m, entry.get("value")), entry.get("reason"), answers)
        item.filter_results = answers
        return item


class PhotoMarkers(Component):
    name = "photo_markers"
    requires = {"filter_results"}
    produces = {"image_analysis": "json"}
    cost = "vision"

    def columns(self, ctx):
        return {**self.produces, **_own(ctx, "photos")}

    def run(self, item, ctx):
        if not item.images:
            return item
        # Photo markers, and the text's questions the text left open.
        wanted = [m for m in ctx.markers if "photos" in m["sources"] and "listing" not in m["sources"]
                  and ({"alert", "text"}.isdisjoint(m["sources"]) or getattr(item, m["name"]) is None)]
        vision = bool(wanted and ctx.vision_model)
        gallery = images.load_gallery(
            item.images, max(1, get_config().image_analysis_max_images) if vision else 1)
        if gallery:
            # The cover's fingerprint finds the same home on another source.
            item.add_facts(image_hash=images.dhash(gallery[0]))
            shared = ctx.session.get(Listing, item.id)
            original = intake.same_photo(ctx.session, shared)
            if original is not None:
                intake.link(ctx.session, shared, original)
                if shared.entity_id != shared.id:
                    reject(item, f"duplicate of #{shared.entity_id} (same photos)", by=self.name)
                    return item
            item.commit()  # before the vision call: keep no write open across it
        if not vision:
            return item
        data = gallery and ask(
            "photo_markers", ctx.vision_model, title=item.title, facts=facts_text(item),
            image_count=len(gallery), markers=_asked(wanted),
            photos=[images.to_data_url(images.downscale(g)) for g in gallery])
        if not data:
            item.image_analysis = {"error": "the vision model did not return a usable answer"
                                   if gallery else "no photo could be downloaded"}
            return item
        got = data.get("answers") if isinstance(data.get("answers"), dict) else {}
        answers = dict(item.filter_results or {})
        found = {m["name"]: coerce(m, got.get(m["name"])) for m in wanted}
        for m in wanted:
            record(item, m, found[m["name"]], "seen in the photos", answers)
        item.filter_results = answers
        item.image_analysis = {**found, "summary": str(data.get("summary") or ""),
                               "images_analysed": len(gallery)}
        return item


# ─── Judgement ───────────────────────────────────────────────────────

def sections(item, ctx) -> list[tuple[str, str]]:
    """What the earlier components found, as prompt sections."""
    out = []
    answers = [f"- {m['question']} {_show(value)}" for m in ctx.markers
               if "listing" not in m["sources"]
               and (value := getattr(item, m["name"])) is not None]
    if answers:
        out.append(("ANSWERS TO THE USER'S QUESTIONS", "\n".join(answers)))
    photos = item.image_analysis
    if photos:
        out.append(("PHOTOS", f"Not available ({photos['error']})." if photos.get("error") else
                    f"{photos.get('images_analysed', '?')} photos: {photos.get('summary', '')}"))
    if item.geo_report:
        out.append(("LOCATION", location.report_text(item.geo_report)))
    if item.market is not None:
        out.append(("MARKET", market.market_text(item.market, item, asking=False)))
    return out


def _number(value, low: float, high: float) -> float | None:
    try:
        return min(max(float(value), low), high)
    except (TypeError, ValueError):
        return None


class Judge(Component):
    name = "ai_judge"
    requires = {"is_relevant", "image_analysis", "geo_report", "market"}
    produces = {"rating_overall": "float", "estimated_value": "int", "value_factor": "float",
                "confidence": "float", "pros": "json", "cons": "json", "eval_reasoning": "text"}
    cost = "ai"

    def columns(self, ctx):
        return {**self.produces, **{f"rating_{r['name']}": "float" for r in ctx.ratings}}

    def run(self, item, ctx):
        data = ask("listing_judge", ctx.model, ctx.hunt.knowledge_base,
                   eval_hint=ctx.hunt.eval_hint or "", sections=sections(item, ctx),
                   ratings=ctx.ratings, **_common(item, ctx, priced=False))
        if data is None:
            logger.warning(f"Judgement failed for listing {item.id}")
            return None
        given = data.get("ratings") if isinstance(data.get("ratings"), dict) else {}
        for r in ctx.ratings + [{"name": "overall"}]:
            setattr(item, f"rating_{r['name']}", _number(given.get(r["name"]), 0, 100))
        value = _number(data.get("estimated_value"), 0, 1e12)
        item.estimated_value = int(value) if value is not None else None
        # 0 is an answer (the model could see no value in it), not a missing one.
        item.value_factor = (round(value / item.price, 2)
                             if value is not None and item.price and item.price > 0 else None)
        confidence = _number(data.get("confidence"), 0, 1) or 0.0
        if any(s.name == "comparables" for s in ctx.steps) and (item.market or {}).get("n", 0) < 3:
            confidence = min(confidence, 0.6)    # too few comparables to price from
        item.confidence = round(confidence, 2)
        item.pros = [str(p) for p in (data.get("pros") or [])][:8]
        item.cons = [str(c) for c in (data.get("cons") or [])][:8]
        item.eval_reasoning = str(data.get("reasoning") or "")
        logger.info(f"Judged listing {item.id} '{item.title}': rating {item.rating_overall}, "
                    f"fair {item.estimated_value} ({item.value_factor}x, confidence={item.confidence})")
        return item
