"""Evaluating one property listing, cheapest checks first.

    prefilter (criteria)        free
    location report + limits   free services, cached
    market comparables          local database
    photos: fingerprint/dedupe  a few downloads
    photo analysis              one vision call (optional)
    judgement                   one text call

Each stage can end the evaluation, so a flat that is too expensive never
costs a lookup and one on a motorway never costs a token. Called from the
evaluation workers through `ai.evaluator.evaluate_listing_single`.
"""

import logging

from dealcourier.ai.client import single_message
from dealcourier.ai.prompts import get_prompt, render_prompt
from dealcourier.config import get_config
from dealcourier.db.engine import get_session
from dealcourier.db.models import Listing, SearchItem
from dealcourier.realestate import dedupe, images, location, market
from dealcourier.realestate.criteria import Criteria, check_size, location_limits, prefilter

logger = logging.getLogger("dealcourier.realestate.evaluator")

# Must-have features become filter questions, answered with the attributes,
# the text and the photos as evidence. Phrased so TRUE means keep.
FEATURE_QUESTIONS = {
    "balcony": "Does it have a private balcony, terrace or loggia?",
    "lift": "Does the building have a lift?",
    "parking": "Is a parking space or garage available with it?",
    "dishwasher": "Does the kitchen have a dishwasher?",
    "washing_machine": "Is there a washing machine in the flat (not only a shared laundry room)?",
    "pets_allowed": "Are pets (cats) allowed, or at least not excluded?",
    "garden": "Is there a private garden or garden access?",
    "view": "Does it have a notable open view (lake, mountains, city)?",
    "wheelchair": "Is it wheelchair accessible?",
    "minergie": "Is the building Minergie-certified or a comparable low-energy standard?",
}

DESCRIPTION_LIMIT = 4000


def _finish(session, listing: Listing, reason: str) -> bool:
    listing.evaluated = True
    listing.passed_filters = False
    listing.eval_reasoning = f"Prefiltered: {reason}"
    session.commit()
    logger.info(f"[PREFILTERED] Listing {listing.id} '{listing.title}': {reason}")
    return True


def filter_questions(item: SearchItem, criteria: Criteria, listing: Listing | None = None) -> list[str]:
    questions = list(item.custom_filters or [])
    # A must-have the listing's alert already guarantees is not asked again:
    # an alert email has no text or features to answer it from, so the model
    # could only say "no evidence" and fail a listing the portal vouched for.
    guaranteed = set(((listing.property_details or {}) if listing else {}).get("guaranteed") or [])
    questions += [FEATURE_QUESTIONS[f] for f in criteria.features
                  if f in FEATURE_QUESTIONS and f not in guaranteed]
    return questions


def criteria_text(criteria: Criteria) -> str:
    parts = [f"{criteria.offer_type} {'/'.join(criteria.categories)}"]
    if criteria.rooms_min is not None or criteria.rooms_max is not None:
        low = f"{criteria.rooms_min:g}" if criteria.rooms_min is not None else "any"
        high = f"{criteria.rooms_max:g}" if criteria.rooms_max is not None else "any"
        parts.append(f"{low} to {high} rooms")
    if criteria.price_max:
        parts.append(f"at most {criteria.price_max} CHF")
    if criteria.area_min:
        parts.append(f"at least {criteria.area_min:g} m²")
    if criteria.areas:
        parts.append("in " + ", ".join(f"{a.label} (+{a.radius_km:g} km)" for a in criteria.areas))
    text = "Wants: " + ", ".join(parts) + "."
    if criteria.features:
        text += " Must have: " + ", ".join(f.replace("_", " ") for f in criteria.features) + "."
    if criteria.anchors:
        text += " Places that matter: " + ", ".join(
            a.label + (f" (at most {a.max_minutes:g} min)" if a.max_minutes else "")
            for a in criteria.anchors) + "."
    return text


def facts_text(listing: Listing) -> str:
    d = listing.property_details or {}
    report = listing.geo_report or {}
    building = report.get("building") or {}
    lines = [f"Title: {listing.title}",
             f"Offer: {d.get('offer_type', '?')} {d.get('category', '')}".strip()]
    if d.get("offer_type") == "rent":
        price = f"Rent: {listing.price} CHF/month gross"
        if d.get("rent_net"):
            price += f" ({d['rent_net']} net + {d.get('rent_charges') or 0} charges)"
    else:
        price = f"Price: {listing.price} CHF"
    lines.append(price)
    if listing.rooms:
        lines.append(f"Rooms: {listing.rooms:g}")
    if listing.living_area_m2:
        lines.append(f"Living area: {listing.living_area_m2:g} m² "
                     f"({listing.price / listing.living_area_m2:.1f} CHF/m²)")
    for key, label in (("floor", "Floor"), ("bathrooms", "Bathrooms"),
                       ("available_from", "Available from"), ("address", "Address")):
        if d.get(key) not in (None, ""):
            lines.append(f"{label}: {d[key]}")
    year = d.get("year_built") or building.get("year_built")
    if year:
        lines.append(f"Built: {year}" + (f", renovated {d['year_renovated']}" if d.get("year_renovated") else ""))
    guaranteed = d.get("guaranteed") or []
    if guaranteed:
        words = {"balcony": "has a balcony", "not_ground_floor": "is not on the ground floor"}
        lines.append("Guaranteed by the portal alert's filters: "
                     + ", ".join(words.get(g, g) for g in guaranteed))
    if d.get("from_email"):
        lines.append("Note: imported from an alert email -- there is no ad text, at most one "
                     "photo, and no floor or feature list. Missing information is not evidence "
                     "against the flat; lower confidence instead.")
    if d.get("price_history"):
        lines.append("Price history: " + ", ".join(
            f"{h['price']} CHF until {h['until']}" for h in d["price_history"]))
    if d.get("features"):
        lines.append("Listed features: " + ", ".join(d["features"]))
    flags = [label for key, label in (("is_temporary", "temporary / sublet"),
                                      ("is_furnished", "furnished")) if d.get(key)]
    if flags:
        lines.append("Flags: " + ", ".join(flags))
    place = ", ".join(x for x in (listing.postcode, listing.location) if x)
    if place:
        lines.append(f"Place: {place}")
    source = listing.platform + (f" (via {d['via']})" if d.get("via") and d["via"] != listing.platform else "")
    lines.append(f"Source: {source}" + (f", advertiser {listing.seller_name}" if listing.seller_name else ""))
    return "\n".join(lines)


def _int(value, fallback=None):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return fallback


def _float(value, fallback=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def evaluate_property_listing(listing_id: int) -> bool:
    cfg = get_config()
    session = get_session()
    try:
        listing = session.get(Listing, listing_id)
        if listing is None or listing.evaluated:
            return False
        item = session.get(SearchItem, listing.search_item_id) if listing.search_item_id else None
        if item is None:
            return _finish(session, listing, "its hunt no longer exists")
        criteria = Criteria.from_item(item)

        if listing.duplicate_of_id:
            return _finish(session, listing, f"duplicate of #{listing.duplicate_of_id}")

        ok, reason = prefilter(listing, criteria)
        if not ok:
            return _finish(session, listing, reason)

        # ── Location ──
        if listing.latitude is not None and cfg.geo_lookups_enabled:
            if listing.geo_report is None:
                listing.geo_report = location.build_report(
                    listing.latitude, listing.longitude, listing.geo_precision, criteria)
                session.commit()
            ok, reason = location_limits(listing.geo_report, criteria)
            if not ok:
                return _finish(session, listing, reason)

        # ── Market ──
        listing.market = market.comparables(session, listing)

        # ── Photos ──
        want_vision = bool(criteria.image_analysis and cfg.vision_model and listing.image_urls)
        gallery = []
        if listing.image_urls:
            count = max(1, cfg.image_analysis_max_images) if want_vision else 1
            gallery = images.load_gallery(listing.image_urls, count)
            if gallery:
                listing.image_hash = images.dhash(gallery[0])
                original = dedupe.find_image_duplicate(session, listing)
                if original:
                    listing.duplicate_of_id = original
                    return _finish(session, listing, f"duplicate of #{original} (same photos)")
        if want_vision:
            if gallery:
                listing.image_analysis = images.analyse(listing, gallery) or {
                    "error": "the vision model did not return a usable answer"}
            else:
                listing.image_analysis = {"error": "no photo could be downloaded"}
        session.commit()

        # ── Judgement ──
        prompt = get_prompt("property_evaluation")
        if prompt is None:
            logger.error("property_evaluation prompt not found")
            return False
        questions = filter_questions(item, criteria, listing)
        user = render_prompt(
            prompt.user_prompt_template,
            hunting_for=item.name,
            criteria_text=criteria_text(criteria),
            facts=facts_text(listing),
            description=(listing.description or "(no text)")[:DESCRIPTION_LIMIT],
            location=location.report_text(listing.geo_report),
            market=market.market_text(listing.market, listing),
            photos=images.analysis_text(listing.image_analysis),
            eval_hint=item.eval_hint or "",
            filters=questions,
        )
        system = prompt.system_prompt
        if item.knowledge_base:
            # Same prefix-caching placement as the goods evaluator.
            system = f"<knowledge_base>\n{item.knowledge_base.strip()}\n</knowledge_base>\n\n{system}"

        result = single_message(system=system, user_content=user)
        if not isinstance(result, dict):
            logger.warning(f"Property evaluation failed for listing {listing.id}")
            return False

        apply_result(listing, result, criteria, item, questions)
        session.commit()
        status = "PASSED" if listing.passed_filters else "FILTERED"
        logger.info(
            f"[{status}] Listing {listing.id} '{listing.title}' -> score {listing.score:.0f}, "
            f"fair {listing.estimated_value} CHF ({listing.value_factor}x, "
            f"confidence={listing.confidence})"
        )
        return True
    except Exception as e:
        session.rollback()
        logger.error(f"Property evaluation crashed for listing {listing_id}: {e}", exc_info=True)
        return False
    finally:
        session.close()


def apply_result(listing: Listing, data: dict, criteria: Criteria, item: SearchItem,
                 questions: list[str]) -> None:
    listing.evaluated = True
    listing.is_relevant = bool(data.get("is_relevant")) if data.get("is_relevant") is not None else None
    reason = data.get("relevance_reason")
    listing.relevance_reason = str(reason)[:200] if reason else None
    listing.eval_reasoning = str(data.get("reasoning") or "")
    listing.estimated_value = _int(data.get("estimated_value"), 0)

    confidence = min(max(_float(data.get("confidence"), 0.0), 0.0), 1.0)
    if (listing.market or {}).get("n", 0) < 3:
        confidence = min(confidence, 0.6)
    listing.confidence = round(confidence, 2)
    listing.score = min(max(_float(data.get("score"), 0.0), 0.0), 100.0)

    pros = [str(p) for p in (data.get("pros") or [])][:8]
    cons = [str(c) for c in (data.get("cons") or [])][:8]
    # components feeds the Deals "Detected" chips; component_values stays empty
    # so the goods product knowledge base never learns about flats.
    listing.components = pros
    listing.component_values = []
    details = dict(listing.property_details or {})
    details["pros"], details["cons"] = pros, cons

    extracted = data.get("extracted") if isinstance(data.get("extracted"), dict) else {}
    if listing.rooms is None and _float(extracted.get("rooms")):
        listing.rooms = _float(extracted["rooms"])
    if listing.living_area_m2 is None and _float(extracted.get("living_area_m2")):
        listing.living_area_m2 = _float(extracted["living_area_m2"])
    for key in ("floor", "available_from", "address"):
        if details.get(key) in (None, "") and extracted.get(key) not in (None, ""):
            details[key] = extracted[key]
    listing.property_details = details

    filters = data.get("filters") if isinstance(data.get("filters"), dict) else {}
    # Keep the question with its answer: the detail view shows both, and the
    # questions can change after the listing was judged.
    for index, question in enumerate(questions, start=1):
        entry = filters.get(f"filter_{index}")
        if isinstance(entry, dict):
            entry["question"] = question
    listing.filter_results = filters

    if listing.price > 0 and listing.estimated_value > 0:
        listing.value_factor = round(listing.estimated_value / listing.price, 2)
    else:
        listing.value_factor = None

    passed = bool(listing.is_relevant)
    # Sizes the model extracted from free text get the same bounds the
    # prefilter applied to the structured ones.
    size_ok, _ = check_size(listing.rooms, listing.living_area_m2, criteria)
    passed = passed and size_ok
    if criteria.min_score is not None:
        passed = passed and listing.score >= criteria.min_score
    if item.min_value_factor is not None and listing.value_factor is not None:
        passed = passed and listing.value_factor >= item.min_value_factor
    answered = [filters.get(f"filter_{i}") for i in range(1, len(questions) + 1)]
    passed = passed and all(isinstance(a, dict) and a.get("passed") for a in answered)
    listing.passed_filters = passed
