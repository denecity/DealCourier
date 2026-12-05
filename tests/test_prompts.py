"""Shipped prompts must stay in sync with the schema they populate.

Both of these have already drifted in practice. The evaluation prompt lost a
whole backfill run to a stored copy that predated `is_relevant`, and the
hunt generator silently stopped setting `include_auctions` /
`include_free` when those fields were added — the AI just never mentioned them,
so every generated hunt quietly took the defaults.

Prompt drift is invisible at runtime: nothing errors, the model simply answers a
question you didn't ask. These tests are the only thing that catches it.
"""

import pytest

from dealcourier.ai.prompts import DEFAULT_PROMPTS, get_default_prompt

# Set once when a hunt is created, never something the AI should decide.
# The term_* knobs tune the sampler against a hunt's *measured* yield, which
# does not exist yet when the hunt is being written -- they inherit defaults
# and are adjusted later from the hunt's own settings.
NOT_AI_GENERATED = {
    "enabled",
    "term_decay",
    "term_min_observations",
    # Which model judges is the owner's cost decision, not the drafter's.
    "model",
    "vision_model",
    # The MCP tools' shorthand for required yes/no markers; the drafter
    # writes markers.
    "custom_filters",
}
# Fields the drafter answers under a friendlier name (ai/generation.hunt_fields).
DRAFTED_AS = {"platforms": "sources", "property_criteria": "criteria", "decide": "target_per_day"}


def prompt(name):
    found = get_default_prompt(name)
    assert found is not None, f"no shipped prompt named {name}"
    return found


def properties(name):
    return (prompt(name)["response_schema"].get("properties") or {}).keys()


# ─── The generator must cover every field the form accepts ────────────────

def test_generator_covers_every_writable_search_item_field():
    """Adding a field to SearchItemCreate without adding it here means the AI
    generator silently leaves it at the default forever."""
    from dealcourier.web.routers.search_items import SearchItemCreate

    expected = {DRAFTED_AS.get(f, f) for f in set(SearchItemCreate.model_fields) - NOT_AI_GENERATED}
    missing = expected - set(properties("hunt_drafting"))
    assert not missing, f"hunt_drafting never sets: {sorted(missing)}"


@pytest.mark.parametrize("field", ["include_auctions", "include_free"])
def test_generator_explains_the_per_item_toggles(field):
    """In the schema is not enough — the model needs to be told what the field
    means, or it guesses."""
    data = prompt("hunt_drafting")
    assert field in data["user_prompt_template"], f"{field} not in the JSON template"
    assert field in data["system_prompt"], f"{field} has no guidance in the system prompt"


# ─── The evaluator must ask for relevance ─────────────────────────────────

def test_evaluation_prompt_asks_for_relevance():
    """The whole term-scoring mechanism is fed by `is_relevant`. A prompt that
    doesn't request it produces evaluations that cost money and teach nothing."""
    data = prompt("listing_extract")
    assert "is_relevant" in properties("listing_extract")
    assert "is_relevant" in data["response_schema"]["required"]
    assert "is_relevant" in data["user_prompt_template"]


def test_evaluation_prompt_separates_relevance_from_deal_quality():
    """`is_relevant` must mean 'right category', not 'good deal' — the term
    scorer treats it as a property of the search term, not of the market. If a
    rewrite ever conflates the two, term scores start tracking today's prices
    and the sampler chases noise."""
    system = prompt("listing_extract")["system_prompt"].lower()
    assert "category" in system, "relevance is not defined in terms of category"
    # The decisive case: a correct product at a bad price is still relevant.
    assert "overpriced" in system and "relevant" in system


# ─── Structural invariants ────────────────────────────────────────────────

@pytest.mark.parametrize("data", DEFAULT_PROMPTS, ids=lambda d: d["name"])
def test_every_required_field_is_declared_in_properties(data):
    schema = data["response_schema"]
    declared = set((schema.get("properties") or {}).keys())
    required = set(schema.get("required") or [])
    assert required <= declared, f"required but undeclared: {sorted(required - declared)}"


@pytest.mark.parametrize("data", DEFAULT_PROMPTS, ids=lambda d: d["name"])
def test_every_declared_field_is_mentioned_in_the_template(data):
    """A field the model is never shown is a field it will not return."""
    template = data["user_prompt_template"]
    declared = (data["response_schema"].get("properties") or {}).keys()
    missing = [f for f in declared if f not in template]
    assert not missing, f"{data['name']} declares but never asks for: {missing}"
