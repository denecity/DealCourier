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
            "terms to maximize coverage on Swiss marketplaces like tutti.ch, ricardo.ch, "
            "and anibis.ch. Mix German and English terms. Include brand names, model "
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
        "name": "listing_evaluation",
        "description": "Evaluates marketplace listings for value, components, and custom filters in a single pass",
        "system_prompt": (
            "You are a used marketplace expert specializing in the Swiss market. "
            "Your job has two independent parts. First, decide whether the "
            "listing is the CATEGORY of product the user is hunting for -- this "
            "is about the kind of item, NOT whether it is a good deal. A "
            "correctly-matching product that is overpriced is still relevant. "
            "Second, estimate its fair market value in CHF and apply any "
            "provided filters. Consider condition, included components, "
            "current market trends, and typical Swiss used-market pricing. "
            "Be precise and conservative. Always return valid JSON with all "
            "required fields. estimated_value MUST be a positive integer (whole "
            "number in CHF, never null, never a string)."
        ),
        "user_prompt_template": (
            "{% if hunting_for %}The user is hunting for: {{ hunting_for }}\n"
            "Judge is_relevant against THAT category.\n\n{% endif %}"
            "Evaluate this marketplace listing:\n\n"
            "Title: {{ title }}\n"
            "Description: {{ description }}\n"
            "{% if product_context %}Known product data: {{ product_context }}{% endif %}\n"
            "{% if eval_hint %}\nEvaluation hint: {{ eval_hint }}\n{% endif %}\n"
            "{% if filters %}"
            "Apply ALL of the following filters and include results in your response:\n"
            "{% for f in filters %}"
            "- filter_{{ loop.index }}: {{ f }}\n"
            "{% endfor %}\n"
            "{% endif %}"
            "Respond ONLY with a JSON object, no markdown:\n"
            "{\n"
            '  "is_relevant": <bool: is this the CATEGORY of item being hunted? '
            'judge the kind of product only, ignore price entirely>,\n'
            '  "relevance_reason": "<short phrase, e.g. \'portable AC unit\' or '
            '\'car part, not an AC\'>",\n'
            '  "estimated_value": <int, CHF, must be > 0>,\n'
            '  "confidence": <float 0.0-1.0>,\n'
            '  "reasoning": "<one sentence>",\n'
            '  "components": ["<part1>", "<part2>"],\n'
            '  "component_values": [<int>, <int>]'
            "{% if filters %},\n"
            '  "filters": {\n'
            "{% for f in filters %}"
            '    "filter_{{ loop.index }}": {"passed": <bool>, "reason": "<why>"}'
            "{% if not loop.last %},{% endif %}\n"
            "{% endfor %}"
            "  }"
            "{% endif %}\n"
            "}"
        ),
        "response_schema": {
            "type": "object",
            "required": ["is_relevant", "estimated_value", "confidence", "reasoning"],
            "properties": {
                "is_relevant": {"type": "boolean"},
                "relevance_reason": {"type": "string"},
                "reasoning": {"type": "string"},
                "estimated_value": {"type": "integer", "minimum": 1},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "components": {"type": "array", "items": {"type": "string"}},
                "component_values": {"type": "array", "items": {"type": "integer"}},
                "filters": {"type": "object"},
            },
        },
    },
    {
        "name": "search_item_generation",
        "description": "Turns a free-text request into a complete search item config, knowledge base included",
        "system_prompt": (
            "You are a Swiss second-hand market expert who configures automated "
            "deal hunters for tutti.ch, ricardo.ch and anibis.ch. Given a short "
            "free-text request from the user, you produce a COMPLETE hunt "
            "configuration: thresholds, term-generation guidance, evaluation "
            "hints, hard filters, and a reference knowledge base.\n\n"
            "Rules:\n"
            "- All prices are CHF and reflect the SWISS used market, which runs "
            "higher than EU/US prices.\n"
            "- Thresholds must be realistic: set them so genuinely good deals "
            "pass and ordinary listings do not. Prefer conservative estimates.\n"
            "- custom_filters are yes/no questions an AI answers per listing to "
            "reject wrong-category or broken items. Phrase each so that TRUE "
            "means 'keep this listing'. Write 2-5 of them.\n"
            "- knowledge_base is long-form markdown reference material used to "
            "price listings: brand tiers, model lineups with typical used price "
            "ranges in CHF, what raises or destroys value, condition red flags, "
            "and common accessories. Be specific and concrete -- name real "
            "models and real numbers, not placeholders. Aim for 400-900 words.\n"
            "- Pick platforms that actually carry the category: tutti (broad "
            "classifieds), ricardo (auctions plus buy-now), anibis (classifieds).\n"
            "- max_distance_km: how far the user would realistically travel to "
            "collect this. Set it by WEIGHT and BULK, not by price: a sewing "
            "machine, an air conditioner or furniture is worth at most ~50km, "
            "a laptop or a GPU ships fine so leave it null. null = no limit.\n"
            "- include_auctions: true unless the category is one where bidding is "
            "pointless or the user clearly wants buy-now only. Listings that are "
            "both an auction and a buy-now always count as buyable.\n"
            "- include_free: true only if free giveaways are genuinely wanted "
            "(bulk lots, spares, repair projects). Default false -- for most "
            "hunts they are noise.\n"
            "- Term counts: the terms you describe become a stable pool that is "
            "sampled from on every run, and terms that stop finding relevant "
            "listings are dropped automatically. A larger pool therefore costs "
            "nothing and widens coverage, so be generous -- 80-120 of each is "
            "reasonable for a broad category.\n"
            "Always return valid JSON and nothing else."
        ),
        "user_prompt_template": (
            "The user wants to hunt for deals. Their request:\n\n"
            "{{ request }}\n\n"
            "Produce the full search item configuration as a JSON object, no "
            "markdown:\n"
            "{\n"
            '  "name": "<short name for this hunt, e.g. \'Bernina sewing machines\'>",\n'
            '  "platforms": ["tutti", "ricardo", "anibis"],\n'
            '  "search_terms_specific_prompt": "<guidance for generating precise '
            'model/brand-level search terms>",\n'
            '  "search_terms_general_prompt": "<guidance for generating broad '
            'category-level search terms>",\n'
            '  "search_terms_specific_count": <int 10-150>,\n'
            '  "search_terms_general_count": <int 10-150>,\n'
            '  "min_price": <int CHF or null>,\n'
            '  "max_price": <int CHF or null>,\n'
            '  "min_profit": <int CHF or null>,\n'
            '  "min_value_factor": <float, e.g. 1.8, or null>,\n'
            '  "max_distance_km": <int km for heavy/bulky items, else null>,\n'
            '  "include_auctions": <true|false>,\n'
            '  "include_free": <true|false>,\n'
            '  "eval_hint": "<a few sentences telling the evaluator how to price '
            'this category>",\n'
            '  "knowledge_base": "<long markdown reference document>",\n'
            '  "custom_filters": ["<yes/no question>", "<yes/no question>"]\n'
            "}"
        ),
        "response_schema": {
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string"},
                "platforms": {"type": "array", "items": {"type": "string"}},
                "search_terms_specific_prompt": {"type": "string"},
                "search_terms_general_prompt": {"type": "string"},
                "search_terms_specific_count": {"type": "integer"},
                "search_terms_general_count": {"type": "integer"},
                "min_price": {"type": ["integer", "null"]},
                "max_price": {"type": ["integer", "null"]},
                "min_profit": {"type": ["integer", "null"]},
                "min_value_factor": {"type": ["number", "null"]},
                "max_distance_km": {"type": ["number", "null"]},
                "include_auctions": {"type": "boolean"},
                "include_free": {"type": "boolean"},
                "eval_hint": {"type": "string"},
                "knowledge_base": {"type": "string"},
                "custom_filters": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "property_evaluation",
        "description": "Judges a flat or house: fair price, overall score for this user, pros and cons, filter questions",
        "system_prompt": (
            "You are a Swiss real-estate advisor helping one person find a home. "
            "You receive a listing's facts, its text, an objective location report "
            "(transit quality class, modelled noise, commute times, building "
            "register, amenities), local market comparables computed from real "
            "listings, and an analysis of its photos.\n\n"
            "Do three things:\n"
            "1. is_relevant: is this the KIND of home being hunted (offer type, "
            "category, roughly the right size)? Ignore price and quality here.\n"
            "2. estimated_value: the fair price in CHF (monthly gross rent for "
            "rentals, total price for purchases). Start from the market "
            "comparables when there are any, then adjust for condition, floor, "
            "light, view, noise, transit and features. If you deviate from the "
            "comparables' median by more than 15%, say why in reasoning. With "
            "fewer than 3 comparables, confidence must be at most 0.6.\n"
            "3. score: 0-100, how attractive this home is FOR THIS USER given "
            "their stated priorities, combining value for money, location "
            "(commutes to their places weigh most), quiet, condition and "
            "features. 50 is an ordinary acceptable flat, 75 is one worth "
            "calling about today, 90+ is rare.\n\n"
            "Treat noise above 60 dB(A) by day as a real drawback, above 65 as "
            "serious. ÖV class A/B is excellent, D or none means car-dependent. "
            "Never invent facts that are not in the input; when something "
            "important is unknown, lower confidence instead. Always return valid "
            "JSON only."
        ),
        "user_prompt_template": (
            "The user is hunting for: {{ hunting_for }}\n"
            "{{ criteria_text }}\n\n"
            "LISTING\n{{ facts }}\n\n"
            "Text:\n{{ description }}\n\n"
            "LOCATION\n{{ location }}\n\n"
            "MARKET\n{{ market }}\n\n"
            "PHOTOS\n{{ photos }}\n"
            "{% if eval_hint %}\nUser's priorities: {{ eval_hint }}\n{% endif %}\n"
            "{% if filters %}"
            "Answer ALL of these questions with the evidence above (text, photos, "
            "features). If the evidence is absent, passed is false:\n"
            "{% for f in filters %}- filter_{{ loop.index }}: {{ f }}\n{% endfor %}\n"
            "{% endif %}"
            "Respond ONLY with a JSON object:\n"
            "{\n"
            '  "is_relevant": <bool>,\n'
            '  "relevance_reason": "<short phrase, e.g. \'3.5-room flat for rent\'>",\n'
            '  "estimated_value": <int CHF, fair price, > 0>,\n'
            '  "confidence": <float 0-1>,\n'
            '  "score": <int 0-100>,\n'
            '  "pros": ["<short>", ...],\n'
            '  "cons": ["<short>", ...],\n'
            '  "extracted": {"rooms": <number or null>, "living_area_m2": <number or null>, '
            '"floor": <int or null>, "available_from": "<date or text or null>", '
            '"address": "<street and number if stated, else null>"},\n'
            '  "reasoning": "<two or three sentences>"'
            "{% if filters %},\n"
            '  "filters": {\n'
            "{% for f in filters %}"
            '    "filter_{{ loop.index }}": {"passed": <bool>, "reason": "<why>"}'
            "{% if not loop.last %},{% endif %}\n"
            "{% endfor %}"
            "  }"
            "{% endif %}\n"
            "}"
        ),
        "response_schema": {
            "type": "object",
            "required": ["is_relevant", "estimated_value", "confidence", "score", "reasoning"],
            "properties": {
                "is_relevant": {"type": "boolean"},
                "relevance_reason": {"type": "string"},
                "estimated_value": {"type": "integer", "minimum": 1},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "score": {"type": "integer", "minimum": 0, "maximum": 100},
                "pros": {"type": "array", "items": {"type": "string"}},
                "cons": {"type": "array", "items": {"type": "string"}},
                "extracted": {"type": "object"},
                "reasoning": {"type": "string"},
                "filters": {"type": "object"},
            },
        },
    },
    {
        "name": "property_image_analysis",
        "description": "Looks at a listing's photos: condition, kitchen, bathroom, light, red flags",
        "system_prompt": (
            "You inspect real-estate listing photos for a prospective tenant or "
            "buyer in Switzerland. Judge only what is visible. Be honest: "
            "advertisers choose flattering angles, wide lenses and good weather, "
            "so look for what they did not intend to show -- worn surfaces, damp "
            "or mould, old appliances, dark rooms, a wall right outside the "
            "window, construction, a busy road. Rate on 1-5 where 3 is an "
            "ordinary, maintained Swiss rental. Use null for anything the "
            "photos do not show. Return valid JSON only."
        ),
        "user_prompt_template": (
            "Listing: {{ title }} ({{ category }}"
            "{% if rooms %}, {{ rooms }} rooms{% endif %}"
            "{% if living_area_m2 %}, {{ living_area_m2 }} m²{% endif %}).\n"
            "{{ image_count }} photos are attached.\n\n"
            "Respond ONLY with a JSON object:\n"
            "{\n"
            '  "rooms_seen": ["living", "kitchen", "bathroom", "bedroom", "floorplan", "exterior", "view", "other"],\n'
            '  "condition": <1-5, overall state of repair>,\n'
            '  "renovation": "<e.g. \'new build\', \'renovated recently\', \'original 1970s\'>",\n'
            '  "kitchen": <1-5 or null>,\n'
            '  "bathroom": <1-5 or null>,\n'
            '  "light": <1-5, natural light>,\n'
            '  "view": "<what is visible from the windows, or null>",\n'
            '  "outdoor_space": "<balcony/terrace/garden and rough size, or null>",\n'
            '  "flooring": "<parquet, tiles, laminate, carpet, or null>",\n'
            '  "red_flags": ["<specific visible problem>", ...],\n'
            '  "staged_or_render": <bool, true if renders, virtual staging or stock photos>,\n'
            '  "summary": "<one sentence>"\n'
            "}"
        ),
        "response_schema": {
            "type": "object",
            "required": ["condition", "summary"],
            "properties": {
                "rooms_seen": {"type": "array", "items": {"type": "string"}},
                "condition": {"type": "integer", "minimum": 1, "maximum": 5},
                "renovation": {"type": ["string", "null"]},
                "kitchen": {"type": ["integer", "null"]},
                "bathroom": {"type": ["integer", "null"]},
                "light": {"type": ["integer", "null"]},
                "view": {"type": ["string", "null"]},
                "outdoor_space": {"type": ["string", "null"]},
                "flooring": {"type": ["string", "null"]},
                "red_flags": {"type": "array", "items": {"type": "string"}},
                "staged_or_render": {"type": "boolean"},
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
