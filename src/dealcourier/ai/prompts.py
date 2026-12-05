"""Prompt template management."""

import logging

from jinja2 import Template
from sqlalchemy import select

from dealcourier.timeutil import utc_now
from dealcourier.db.engine import get_session
from dealcourier.db.models import Prompt

logger = logging.getLogger("dealcourier.ai.prompts")

# Default prompts seeded on first run
DEFAULT_PROMPTS = [
    {
        "name": "search_generation",
        "description": "Generates search term variations for marketplace coverage",
        "system_prompt": (
            "You are a marketplace search expert. Generate creative variations of search "
            "terms to maximize coverage on second-hand marketplaces like tutti.ch, ricardo.ch, "
            "anibis.ch, eBay and kleinanzeigen.de. Mix German and English terms. Include brand names, model "
            "variations, common misspellings, and colloquial terms."
        ),
        "user_prompt_template": (
            "Generate search term variations for: {{ name }}\n\n"
            "{% if specific_prompt %}Specific terms guidance: {{ specific_prompt }}{% endif %}\n"
            "{% if general_prompt %}General terms guidance: {{ general_prompt }}{% endif %}\n\n"
            "Generate {{ specific_count }} specific search terms and {{ general_count }} general search terms.\n\n"
            "Respond with JSON only:\n"
            '{"specific_search_terms": ["term1", "term2", ...], "general_search_terms": ["term1", "term2", ...]}'
        ),
        "response_schema": {
            "type": "object",
            "properties": {
                "specific_search_terms": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "general_search_terms": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
        },
    },
    {
        "name": "hunt_drafting",
        "description": "Turns a free-text request into a complete hunt: preset, criteria, places, markers, ratings, metrics, search guidance, knowledge base",
        "system_prompt": (
            "You configure automated hunters that watch online listings for one person "
            "and alert them to the good ones. Given their request in their own words, you "
            "draft the COMPLETE hunt as JSON. Everything you leave out takes the preset's "
            "defaults.\n\n"
            "How a hunt works: listings are fetched from its sources, cheap rules drop "
            "the clear misses, a model answers the hunt's markers from the text (and "
            "photos, where the preset looks at them), required yes/no markers answered "
            "'no' fail the listing, then a judge estimates a fair value without seeing the "
            "price and rates each rating criterion 0-100. The rank is the weighted mean of "
            "the ratings; the best pass and are alerted.\n\n"
            "Rules:\n"
            "- preset: pick the one that fits (see the list in the request). It decides how "
            "listings are found: 'flat' searches places (areas), 'item' and 'job' search "
            "with generated search terms.\n"
            "- Prices are in the user's local currency and reflect their local market.\n"
            "- markers are the facts worth knowing about every listing, one column each. "
            "Types: yes/no, number, choice (give choices), text. Sources: text (the model "
            "reads the ad), photos (only for the flat preset), listing (a fact the source "
            "may already know: rooms, living_area_m2, floor). A yes/no marker is phrased so "
            "that YES means keep it; set require=true only for real dealbreakers (wrong kind "
            "of thing, broken, a must-have the user named). Names are short snake_case. "
            "Write 2-6; the preset's own markers (listed with it) are kept, so do not "
            "repeat them. A flat's must-have balcony is named 'balcony' with sources "
            "[alert, text, photos]: alert emails filtered for one vouch for it.\n"
            "- ratings: what the judge scores besides 'overall', as {name, question, "
            "weight}. Never the price (value for money is worked out separately). Leave "
            "out to keep the preset's.\n"
            "- metrics: figures computed for every listing and shown on it, as {name, label, "
            "formula, unit, decimals, better, pin, pass}. A formula is arithmetic over the "
            "listing's fields (price, rooms, living_area_m2, estimated_value, value_factor, "
            "distance_km) and the markers' names, e.g. price per m² is "
            "'price / living_area_m2'; a listing missing an input shows no value. better is "
            "'lower' or 'higher'; pin the 1-3 the user will look at first; pass {min, max} "
            "only for a hard limit the user named. Write 0-3 that this request makes worth "
            "knowing; the preset's own (price per m² for a flat, the discount for an item) "
            "are kept.\n"
            "- areas and places: name real places (a town, a district, an address, an "
            "employer's site). areas = where to search (flat preset only), with a radius "
            "in km. places = where the user travels to often, with an optional limit in "
            "minutes; prefer the user's own saved places by their exact label.\n"
            "- Item thresholds: min_value_factor (fair value / price, e.g. 1.3) and "
            "min_profit find deals; max_distance_km only for heavy or bulky things the "
            "user must collect (null when it ships). include_auctions: true unless bidding "
            "is pointless for the category; include_free only when giveaways are wanted.\n"
            "- Search terms (item and job): describe what terms to generate, not the terms; "
            "specific = brand/model/job-title level, general = category level. Terms that "
            "find nothing are dropped automatically, so be generous (40-120 each).\n"
            "- knowledge_base: for an item, long-form markdown used to price listings: "
            "brand tiers, models with typical used prices, what raises or destroys value, "
            "red flags, accessories; real names and numbers, 400-900 words. For a flat or a "
            "job, a short note on the local market, or empty.\n"
            "- eval_hint: a few sentences telling the judge what matters to this user.\n"
            "- target_per_day: how many alerts a day the user wants, if they say so.\n"
            "Always return valid JSON and nothing else."
        ),
        "user_prompt_template": (
            "Presets:\n{% for p in presets %}- {{ p.name }}: {{ p.label }}. {{ p.about }}"
            "{% if p.markers %} Its markers: {{ p.markers | join(', ') }}.{% endif %}\n{% endfor %}\n"
            "Sources by preset: {% for name, s in sources.items() %}{{ name }}: {{ s | join(', ') }}"
            "{% if not loop.last %}; {% endif %}{% endfor %}.\n"
            "The user lives in {{ country or 'an unknown country' }}."
            "{% if places %} Their saved places: {{ places | join(', ') }}.{% endif %}\n\n"
            "Their request:\n\n{{ request }}\n\n"
            "Draft the hunt as one JSON object, no markdown; omit what does not apply:\n"
            "{\n"
            '  "preset": "flat" | "item" | "job",\n'
            '  "name": "<short name, e.g. \'3.5 rooms in Winterthur\' or \'Bernina sewing machines\'>",\n'
            '  "sources": ["<source>", ...],\n'
            '  "criteria": {"offer_type": "rent" | "buy", "categories": ["apartment" | "house" | "room"], '
            '"rooms_min": <n>, "rooms_max": <n>, "price_min": <n>, "price_max": <n>, "area_min": <m²>, '
            '"area_max": <m²>, "exclude_temporary": <bool>, "exclude_furnished": <bool>},\n'
            '  "areas": [{"place": "<town or district>", "radius_km": <n>}],\n'
            '  "places": [{"place": "<saved label or address>", "max_minutes": <n or null>}],\n'
            '  "min_price": <n or null>, "max_price": <n or null>, "min_profit": <n or null>,\n'
            '  "min_value_factor": <n or null>, "max_distance_km": <n or null>,\n'
            '  "include_auctions": <bool>, "include_free": <bool>,\n'
            '  "search_terms_specific_prompt": "<guidance>", "search_terms_general_prompt": "<guidance>",\n'
            '  "search_terms_specific_count": <int>, "search_terms_general_count": <int>,\n'
            '  "eval_hint": "<what matters to them>",\n'
            '  "knowledge_base": "<markdown>",\n'
            '  "markers": [{"name": "<snake_case>", "type": "yes/no" | "number" | "choice" | "text", '
            '"question": "<question>", "sources": ["text"], "choices": [], "require": <bool>}],\n'
            '  "ratings": [{"name": "<snake_case>", "question": "<what it rates>", "weight": <n>}],\n'
            '  "metrics": [{"name": "<snake_case>", "label": "<label>", "formula": "<formula>", '
            '"unit": "<unit or money>", "decimals": <int>, "better": "lower" | "higher", "pin": <bool>}],\n'
            '  "target_per_day": <n or null>\n'
            "}"
        ),
        "response_schema": {
            "type": "object",
            "required": ["preset", "name"],
            "properties": {
                "preset": {"type": "string"},
                "name": {"type": "string"},
                "sources": {"type": "array", "items": {"type": "string"}},
                "criteria": {"type": "object"},
                "areas": {"type": "array", "items": {"type": "object"}},
                "places": {"type": "array", "items": {"type": "object"}},
                "min_price": {"type": ["number", "null"]},
                "max_price": {"type": ["number", "null"]},
                "min_profit": {"type": ["number", "null"]},
                "min_value_factor": {"type": ["number", "null"]},
                "max_distance_km": {"type": ["number", "null"]},
                "include_auctions": {"type": "boolean"},
                "include_free": {"type": "boolean"},
                "search_terms_specific_prompt": {"type": "string"},
                "search_terms_general_prompt": {"type": "string"},
                "search_terms_specific_count": {"type": "integer"},
                "search_terms_general_count": {"type": "integer"},
                "eval_hint": {"type": "string"},
                "knowledge_base": {"type": "string"},
                "markers": {"type": "array", "items": {"type": "object"}},
                "ratings": {"type": "array", "items": {"type": "object"}},
                "metrics": {"type": "array", "items": {"type": "object"}},
                "target_per_day": {"type": ["number", "null"]},
            },
        },
    },
    {
        "name": "listing_extract",
        "description": "Reads a listing's text: is it what is hunted, and the answers to the hunt's markers",
        "system_prompt": (
            "You read one listing for someone's hunt and answer questions about it from "
            "the listing alone. First decide is_relevant: is this the CATEGORY of thing "
            "being hunted? That is about the kind of thing, NOT whether it is a good "
            "deal: a matching item that is overpriced is still relevant. Then answer "
            "each question with your best judgement from the facts and the text, as a "
            "careful buyer reading the ad would. Answer null only when the listing says "
            "nothing that bears on the question. Always return valid JSON only."
        ),
        "user_prompt_template": (
            "The user is hunting for: {{ hunting_for }}\n"
            "{% if wants %}{{ wants }}\n{% endif %}\n"
            "LISTING\n{{ facts }}\n\n"
            "Text:\n{{ description }}\n\n"
            "{% if markers %}Questions:\n"
            "{% for m in markers %}- {{ m.name }} ({{ m.kind }}): {{ m.question }}\n{% endfor %}\n"
            "{% endif %}"
            "Respond ONLY with a JSON object:\n"
            "{\n"
            '  "is_relevant": <bool: is this the category of thing being hunted? '
            "judge the kind only, ignore price and quality>,\n"
            '  "relevance_reason": "<short phrase, e.g. \'portable AC unit\' or '
            "'car part, not an AC'>\""
            "{% if markers %},\n"
            '  "answers": {\n'
            "{% for m in markers %}"
            '    "{{ m.name }}": {"value": <{{ m.kind }}, or null>, "reason": "<short>"}'
            "{% if not loop.last %},{% endif %}\n"
            "{% endfor %}"
            "  }"
            "{% endif %}\n"
            "}"
        ),
        "response_schema": {
            "type": "object",
            "required": ["is_relevant"],
            "properties": {
                "is_relevant": {"type": "boolean"},
                "relevance_reason": {"type": "string"},
                "answers": {"type": "object"},
            },
        },
    },
    {
        "name": "listing_judge",
        "description": "Judges a listing for a hunt: fair value, a rating per criterion and overall, pros and cons",
        "system_prompt": (
            "You judge one listing for one person's hunt. You receive what they are "
            "hunting for and why, the listing's facts and text, and whatever has been "
            "worked out about it: answers to their questions, a photo analysis, a "
            "location report, market comparables. You are deliberately NOT told the "
            "asking price, so that your valuation is unbiased; it is compared with the "
            "price afterwards. Use only that evidence and never invent facts; when "
            "something important is unknown, lower confidence instead.\n\n"
            "1. estimated_value: what this would typically sell or let for on the "
            "market it is offered in, a whole number in the listing's currency "
            "(monthly rent for a rental), or 0 if it is worth nothing. Start from the "
            "market comparables when there are any; if you deviate from their median "
            "by more than 15%, say why in reasoning.\n"
            "2. ratings: each criterion 0-100 for THIS person, and overall, all "
            "regardless of price. 50 is ordinary and acceptable, 75 is very good, 90+ "
            "is rare.\n"
            "3. pros and cons: short phrases, the strongest first.\n\n"
            "Always return valid JSON only."
        ),
        "user_prompt_template": (
            "The user is hunting for: {{ hunting_for }}\n"
            "{% if wants %}{{ wants }}\n{% endif %}"
            "{% if eval_hint %}Their priorities: {{ eval_hint }}\n{% endif %}\n"
            "LISTING\n{{ facts }}\n\n"
            "Text:\n{{ description }}\n"
            "{% for title, body in sections %}\n{{ title }}\n{{ body }}\n{% endfor %}\n"
            "Rate these criteria 0-100 for this user:\n"
            "{% for r in ratings %}- {{ r.name }}: {{ r.question }}\n{% endfor %}"
            "- overall: everything they care about, together\n\n"
            "Respond ONLY with a JSON object:\n"
            "{\n"
            '  "estimated_value": <int, what it is worth, not knowing its price>,\n'
            '  "confidence": <float 0-1>,\n'
            '  "ratings": { '
            '{% for r in ratings %}"{{ r.name }}": <int 0-100>, {% endfor %}"overall": <int 0-100> },\n'
            '  "pros": ["<short>", ...],\n'
            '  "cons": ["<short>", ...],\n'
            '  "reasoning": "<two or three sentences>"\n'
            "}"
        ),
        "response_schema": {
            "type": "object",
            "required": ["estimated_value", "confidence", "ratings", "reasoning"],
            "properties": {
                "estimated_value": {"type": "integer", "minimum": 0},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "ratings": {"type": "object"},
                "pros": {"type": "array", "items": {"type": "string"}},
                "cons": {"type": "array", "items": {"type": "string"}},
                "reasoning": {"type": "string"},
            },
        },
    },
    {
        "name": "photo_markers",
        "description": "Looks at a listing's photos and answers the hunt's photo markers",
        "system_prompt": (
            "You inspect the photos of one listing for someone deciding whether to act "
            "on it. Judge only what is visible. Advertisers choose flattering angles, "
            "wide lenses and good weather, so look for what they did not intend to "
            "show. Answer null for anything the photos do not show. Return valid JSON "
            "only."
        ),
        "user_prompt_template": (
            "LISTING\n{{ facts }}\n\n"
            "{{ image_count }} photos are attached.\n\n"
            "Questions:\n"
            "{% for m in markers %}- {{ m.name }} ({{ m.kind }}): {{ m.question }}\n{% endfor %}\n"
            "Respond ONLY with a JSON object:\n"
            "{\n"
            '  "answers": { '
            '{% for m in markers %}"{{ m.name }}": <{{ m.kind }}, or null>'
            '{% if not loop.last %}, {% endif %}{% endfor %} },\n'
            '  "summary": "<one sentence>"\n'
            "}"
        ),
        "response_schema": {
            "type": "object",
            "required": ["answers", "summary"],
            "properties": {
                "answers": {"type": "object"},
                "summary": {"type": "string"},
            },
        },
    },
]


def get_default_prompt(name: str) -> dict | None:
    """Look up the shipped defaults for a prompt by name."""
    for prompt_data in DEFAULT_PROMPTS:
        if prompt_data["name"] == name:
            return prompt_data
    return None


def _apply_defaults(prompt: Prompt, prompt_data: dict) -> None:
    """Copy the shipped default values onto a prompt row."""
    for key, value in prompt_data.items():
        if key != "name":
            setattr(prompt, key, value)


def seed_default_prompts() -> None:
    """Insert missing prompts and refresh untouched ones to the latest defaults.

    Prompts the user has edited in the UI are left alone -- they carry
    `customized=True`, and blindly restoring defaults over them on every
    startup would silently throw away their tuning. Use reset_prompt() to
    deliberately go back to the shipped version.
    """
    session = get_session()
    try:
        for prompt_data in DEFAULT_PROMPTS:
            existing = session.execute(
                select(Prompt).where(Prompt.name == prompt_data["name"])
            ).scalar_one_or_none()

            if existing is None:
                session.add(Prompt(**prompt_data))
                logger.info(f"Seeded default prompt: {prompt_data['name']}")
            elif existing.customized:
                logger.info(
                    f"Keeping customized prompt: {prompt_data['name']} "
                    f"(edited in the UI; defaults not reapplied)"
                )
            else:
                _apply_defaults(existing, prompt_data)
                logger.info(f"Updated default prompt: {prompt_data['name']}")

        session.commit()
    except Exception as e:
        session.rollback()
        logger.error(f"Failed to seed prompts: {e}")
    finally:
        session.close()


def reset_prompt(prompt_id: int) -> Prompt | None:
    """Restore a prompt to its shipped defaults and clear the customized flag.

    Returns the updated prompt, or None if it doesn't exist or has no default
    (i.e. it isn't one of the prompts DealCourier ships).
    """
    session = get_session()
    try:
        prompt = session.get(Prompt, prompt_id)
        if prompt is None:
            return None

        prompt_data = get_default_prompt(prompt.name)
        if prompt_data is None:
            return None

        _apply_defaults(prompt, prompt_data)
        prompt.customized = False
        prompt.updated_at = utc_now()
        session.commit()
        session.refresh(prompt)
        session.expunge(prompt)
        logger.info(f"Reset prompt to default: {prompt.name}")
        return prompt
    except Exception as e:
        session.rollback()
        logger.error(f"Failed to reset prompt {prompt_id}: {e}")
        return None
    finally:
        session.close()


def get_prompt(name: str) -> Prompt | None:
    """Load a prompt template by name."""
    session = get_session()
    try:
        return session.execute(
            select(Prompt).where(Prompt.name == name)
        ).scalar_one_or_none()
    finally:
        session.close()


def render_prompt(template_str: str, **kwargs) -> str:
    """Render a Jinja2 prompt template with the given variables."""
    template = Template(template_str)
    return template.render(**kwargs)
