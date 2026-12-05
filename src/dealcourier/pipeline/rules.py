"""Gates: the hunt's scope checks and its metrics' gates, run as early as
what they read is known.

A rules component (`rules`, `location_rules`, `marker_rules`, and `decide`
after the judge) first keeps the hunt to its scope (pipeline/config.rules),
then runs the gates of the metrics whose values can be known by then
(pipeline/metrics.plan), and rejects on the first that fails. Each check
returns a reason, None when the listing qualifies, or UNKNOWN when the value
it needs is missing; unknown passes unless the metric says `if_unknown:
fail`, and then only once nothing later can fill it in (tutti listings often
lack rooms or area until the model reads them from the text, and rejecting on
"unknown" would throw away exactly the private listings the portals never see).

Must-have features are not gates on the listing's attributes. Advertisers
tick attribute boxes unreliably, and a balcony mentioned only in the text or
visible only in the photos is still a balcony -- each is a metric the model
answers, and the gate is on its answer.
"""

import logging
import re

from dealcourier.pipeline import Component, metrics
from dealcourier.pipeline.config import components, rules

logger = logging.getLogger("dealcourier.pipeline.rules")

UNKNOWN = metrics.UNKNOWN
# Matched by realestate/scrape.release_priority, which re-judges these once
# the period ends -- keep the prefix in step.
PRIORITY_REASON = "Flatfox premium members only"


class Rules(Component):
    """Gates before the model reject (`rejected`); gates on its answers fail
    (`failed`). The verdict on what survives is decide's (pipeline/decide).
    Each also keeps the hunt's formula metrics' columns up to date."""

    cost = "free"
    produces = {"state": "str", "reject_reason": "text", "rejected_by": "str"}

    def __init__(self, name: str, requires: set[str], state: str = "rejected"):
        self.name, self.requires, self.state = name, requires, state

    def columns(self, ctx):
        return {**self.produces, **metrics.columns(metrics.of(ctx.hunt))}

    def run(self, item, ctx):
        for rule in rules(ctx.hunt).get(self.name, []):
            check = CHECKS.get(rule["check"])
            if check is None:
                logger.warning(f"Unknown check {rule['check']!r} in hunt {ctx.hunt.id}'s rules")
                continue
            reason = check(item, rule)
            if reason is UNKNOWN:
                reason = (f"{rule.get('label') or rule['check'].replace('_', ' ')} unknown"
                          if rule.get("if_unknown") == "fail" else None)
            if reason:
                reject(item, reason, self.state, self.name)
                return item
        found = getattr(ctx, "metrics", None)
        found = metrics.of(ctx.hunt) if found is None else found
        env = getattr(ctx, "env", None) or metrics.Env.of(ctx.hunt)
        metrics.fill(item, found, env)
        steps = [s.name for s in getattr(ctx, "steps", None) or []]             or components(ctx.hunt) or list(metrics.DEFAULT_STEPS)
        for m, last in metrics.plan(found, steps).get(self.name, []):
            reason = metrics.gate(item, m, last, env)
            if reason:
                reject(item, reason, self.state, self.name)
                return item
        return item


def reject(item, reason: str, state: str = "rejected", by: str | None = None) -> None:
    item.state, item.reject_reason, item.rejected_by = state, reason, by


# ─── Scope checks: (item, rule) -> reason | None | UNKNOWN ─────────
# Listing facts beyond the core fields are attributes, read as `item.<key>`.

def duplicate(item, rule):
    if item.entity_id not in (None, item.id):
        return f"duplicate of #{item.entity_id}"


def offer_type(item, rule):
    offer = item.offer_type
    if offer and offer != rule["is"]:
        return f"offer type {offer}, hunting {rule['is']}"


def category(item, rule):
    found = item.category
    if found and found not in rule["in"]:
        return f"category {found} not in {', '.join(rule['in'])}"


def premium(item, rule):
    # Contactable by Flatfox premium members only, for now.
    from dealcourier.connectors.flatfox import priority_active

    until = item.priority_until
    if priority_active(until):
        return f"{PRIORITY_REASON} until {until[:10]}"


# Sublets and fixed-term lets, in the words advertisers actually use. The
# portals' own "temporary" flag is set by the advertiser and often isn't, so
# the text is checked for every source. "unbefristet" (open-ended) must not
# match: \b keeps "un" out, and the lookbehind keeps out "nicht befristet".
_TEMPORARY_TEXT = re.compile(
    r"(?<!nicht )\b(befristet|untermiete|zwischenmiete|sous-location|"
    r"location temporaire|sublet|temporary (?:rental|let))",
    re.I,
)

# Rooms in a shared flat, which flatfox and tutti often file as "apartment".
_SHARED_TEXT = re.compile(
    r"\b(wg[- ]?zimmer|zimmer in (?:einer |unserer )?wg|in (?:einer |unserer )?wg\b|"
    r"mitbewohner|shared (?:flat|apartment)|flatshare|room in (?:a |our )?shared|"
    r"colocation|chambre (?:en|dans une) colocation)",
    re.I,
)


def shared(item, rule):
    if _SHARED_TEXT.search(f"{item.title or ''}\n{(item.text or '')[:400]}"):
        return "room in a shared flat"


def temporary(item, rule):
    # Title plus the start of the text: a long description can mention a
    # "befristeter Parkplatz" deep down without the flat being temporary.
    text = f"{item.title or ''}\n{(item.text or '')[:600]}"
    if item.is_temporary or _TEMPORARY_TEXT.search(text):
        return "temporary / sublet"


CHECKS = {f.__name__: f for f in (duplicate, offer_type, category, shared, premium, temporary)}
