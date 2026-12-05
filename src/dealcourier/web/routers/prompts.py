"""Prompt template editing API."""


from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy import select

from dealcourier.timeutil import utc_now
from dealcourier.db.engine import get_session
from dealcourier.db.models import Prompt
from dealcourier.ai.client import single_message
from dealcourier.ai.prompts import get_default_prompt, render_prompt, reset_prompt
from dealcourier.web.auth import require_admin

router = APIRouter(tags=["prompts"])


class PromptUpdate(BaseModel):
    system_prompt: str | None = None
    user_prompt_template: str | None = None
    response_schema: dict | None = None
    description: str | None = None


class PromptTest(BaseModel):
    sample_data: dict


class PromptModelUpdate(BaseModel):
    model: str


@router.get("/models")
def list_available_models():
    """Model ids offered by the configured backend, for the Prompts tab dropdown.

    Always includes the currently-configured models so the dropdown can show
    the active selection even when the provider's /models call fails.
    """
    from dealcourier.ai.providers import get_provider
    from dealcourier.config import get_config

    cfg = get_config()
    configured = [
        m for m in (cfg.default_model, cfg.terms_model, cfg.search_item_model) if m
    ]

    try:
        available = get_provider().list_models()
    except Exception:
        available = []

    # The configured models are always listed, even when the provider call
    # fails -- otherwise the dropdown could not show the active selection, and
    # saving would silently switch the model out from under you.
    known = {m["id"] for m in available}
    for model_id in configured:
        if model_id not in known:
            available.append({"id": model_id, "prompt": None, "completion": None})

    return {
        "models": sorted(available, key=lambda m: m["id"]),
        "from_provider": bool(known),
    }


@router.put("/prompts/{prompt_id}/model", dependencies=[Depends(require_admin)])
def set_prompt_model(prompt_id: int, data: PromptModelUpdate):
    """Point a prompt at a different model, persisting it to config.yaml."""
    from dealcourier.config import prompt_model_key, set_config_value

    session = get_session()
    try:
        prompt = session.get(Prompt, prompt_id)
        if prompt is None:
            return {"error": "Not found"}
        name = prompt.name
    finally:
        session.close()

    key = prompt_model_key(name)
    if key is None:
        return {"error": f"Prompt '{name}' has no configurable model"}

    try:
        set_config_value(key, data.model.strip())
    except ValueError as e:
        return {"error": str(e)}

    from dealcourier.config import resolve_prompt_model

    return {
        "name": name,
        "model_config_key": key,
        "configured_model": data.model.strip(),
        "effective_model": resolve_prompt_model(name),
    }


@router.get("/prompts")
def list_prompts():
    session = get_session()
    try:
        prompts = session.execute(
            select(Prompt).order_by(Prompt.name)
        ).scalars().all()
        return [_prompt_to_dict(p) for p in prompts]
    finally:
        session.close()


@router.get("/prompts/{prompt_id}")
def get_prompt(prompt_id: int):
    session = get_session()
    try:
        prompt = session.get(Prompt, prompt_id)
        if prompt is None:
            return {"error": "Not found"}
        return _prompt_to_dict(prompt)
    finally:
        session.close()


@router.put("/prompts/{prompt_id}", dependencies=[Depends(require_admin)])
def update_prompt(prompt_id: int, data: PromptUpdate):
    session = get_session()
    try:
        prompt = session.get(Prompt, prompt_id)
        if prompt is None:
            return {"error": "Not found"}

        for field, value in data.model_dump(exclude_unset=True).items():
            setattr(prompt, field, value)
        # Mark as user-tuned so startup seeding stops reapplying the shipped
        # defaults over it. Reversible via POST /prompts/{id}/reset.
        prompt.customized = True
        prompt.updated_at = utc_now()

        session.commit()
        session.refresh(prompt)
        return _prompt_to_dict(prompt)
    except Exception as e:
        session.rollback()
        return {"error": str(e)}
    finally:
        session.close()


@router.post("/prompts/{prompt_id}/reset", dependencies=[Depends(require_admin)])
def reset_prompt_to_default(prompt_id: int):
    """Discard user edits and restore the prompt DealCourier ships with."""
    prompt = reset_prompt(prompt_id)
    if prompt is None:
        return {"error": "Not found, or this prompt has no shipped default"}
    return _prompt_to_dict(prompt)


@router.post("/prompts/{prompt_id}/test", dependencies=[Depends(require_admin)])
def test_prompt(prompt_id: int, data: PromptTest):
    """Test a prompt with sample data and return the AI response."""
    session = get_session()
    try:
        prompt = session.get(Prompt, prompt_id)
        if prompt is None:
            return {"error": "Not found"}

        rendered = render_prompt(prompt.user_prompt_template, **data.sample_data)

        result = single_message(
            system=prompt.system_prompt,
            user_content=rendered,
        )

        return {
            "rendered_prompt": rendered,
            "response": result,
        }
    finally:
        session.close()


def _prompt_to_dict(prompt: Prompt) -> dict:
    from dealcourier.config import get_config, prompt_model_key, resolve_prompt_model

    key = prompt_model_key(prompt.name)
    return {
        "id": prompt.id,
        "name": prompt.name,
        # Which config key this prompt's model comes from, what that key is set
        # to, and what it resolves to after the fallback chain.
        "model_config_key": key,
        "configured_model": getattr(get_config(), key, "") if key else "",
        "effective_model": resolve_prompt_model(prompt.name),
        "system_prompt": prompt.system_prompt,
        "user_prompt_template": prompt.user_prompt_template,
        "response_schema": prompt.response_schema,
        "description": prompt.description,
        "customized": bool(prompt.customized),
        "has_default": get_default_prompt(prompt.name) is not None,
        "updated_at": prompt.updated_at.isoformat() if prompt.updated_at else None,
    }
