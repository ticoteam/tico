"""Decide on the team's own model: what `backend/judge.py` asks when the server has neither a Tico AI Gateway key nor a
TypeSafe key. Exactly one source answers, in this order:

1. the model named in the environment (`TICO_DECIDE_PROVIDER` or `TICO_DECIDE_BASE_URL`, `TICO_DECIDE_MODEL`,
   `TICO_DECIDE_API_KEY`). Once any of them is set, the environment decides alone: a setting that is wrong or missing
   turns Decide off and says why, and never sends the team's text to another provider instead;
2. the company's own API key saved in Settings > Providers, on that provider's inexpensive model. Only a key an owner
   or admin saved for the company counts: a person's key pays for what they chose, never for the whole server;
3. the company's OpenRouter key, the one given to the Assistant itself (backend/openrouter_key.py).

A provider's usual key on its own (`ANTHROPIC_API_KEY` and the like) turns nothing on: servers hold those for other
things. The transport, the prompt and the checks on an answer are `clients/judge.py` `llm_decide`.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from clients import judge as J

# The inexpensive, fast model each provider's key is asked for when none is named (backend/providers.py PRICES).
DEFAULT_MODELS = {
    "anthropic": "claude-haiku-5-5",
    "openai": "gpt-6-luna",
    "google": "gemini-3.5-flash-lite",
    "openrouter": "deepseek/deepseek-v4.1-flash",
}
# The saved key kinds (backend/model_subscriptions.py API_KINDS) and the provider each one asks.
KEY_KINDS = {"anthropic_key": "anthropic", "openai_key": "openai"}
OPENROUTER = "openrouter"  # the provider, and the `own` of its saved key's step
SERVER_PROVIDERS = ("openai-compatible", "local")  # names for a model server of the team's own, which needs a URL
ENV = "env"  # a step's `own` when the environment names it; a saved key's step has its kind there


@dataclass(frozen=True)
class Named:
    """The model the environment names, ready to ask; `why` says what is missing when it cannot be."""

    provider: str = ""
    model: str = ""
    base_url: str = ""
    key: str = field(default="", repr=False)
    why: str = ""


def named(settings: Any) -> Named | None:
    """The environment's choice, or None when it makes none."""
    provider = settings.decide_provider.strip().lower()
    model, base_url, key = settings.decide_model, settings.decide_base_url, settings.decide_api_key
    if not (provider or model or base_url or key):
        return None
    if base_url:
        try:
            J.chat_url(base_url)
        except J.JudgeError:
            return Named(why="TICO_DECIDE_BASE_URL is not an https:// URL, or an http:// one on your own network")
        if not model:
            return Named(why="TICO_DECIDE_MODEL is not set")
        # Only the key set for this server: a provider's own key is never sent to another address.
        return Named(provider or SERVER_PROVIDERS[0], model, base_url, key)
    if not provider:
        return Named(why="set TICO_DECIDE_PROVIDER or TICO_DECIDE_BASE_URL")
    if provider in SERVER_PROVIDERS:
        return Named(why="TICO_DECIDE_BASE_URL is not set")
    if provider not in J.LLM_URLS:
        return Named(why="TICO_DECIDE_PROVIDER is not a provider Tico knows")
    model = model or DEFAULT_MODELS.get(provider, "")
    if not model:
        return Named(why="TICO_DECIDE_MODEL is not set")
    key = key or os.environ.get(J.LLM_KEYS[provider], "").strip()
    if not key:
        return Named(why=f"set TICO_DECIDE_API_KEY or {J.LLM_KEYS[provider]}")
    return Named(provider, model, "", key)


def saved_key(c: Any, *kinds: str) -> dict[str, Any] | None:
    """The company's first usable saved key of `kinds` (any kind when none is named), Anthropic's before OpenAI's and the
    oldest first: no personal owner, not waiting to be replaced, not one that belongs to a single computer, and with its
    value still there, so a broken row never hides a working one."""
    kinds = kinds or tuple(KEY_KINDS)
    row = c.execute(
        "SELECT s.* FROM model_subscriptions s LEFT JOIN credentials v ON v.id=s.credential_id "
        f"WHERE s.owner_id='' AND s.kind IN ({','.join('?' * len(kinds))}) AND s.status<>'needs_reconnect' "
        "AND coalesce(v.source,'') NOT LIKE 'computer:%' "
        # A row with no credential keeps its value in `sealed` (model_subscriptions.value_of).
        "AND CASE WHEN coalesce(s.credential_id,'')='' THEN s.sealed<>'' ELSE coalesce(length(v.ciphertext),0)>0 END "
        "ORDER BY s.kind, s.created_at, s.id LIMIT 1",
        kinds,
    ).fetchone()
    return dict(row) if row else None


def _saved_step(store: Any, vault: Any, kind: str, provider: str, timeout: float) -> Callable[..., Any]:
    """The engine for a saved key, read at each call so replacing or removing it counts at once."""
    model = DEFAULT_MODELS[provider]

    def engine(state: Any, questions: Any, label: str | None = None, evidence: bool = False) -> dict[str, Any]:
        from . import model_subscriptions
        from .credentials import Vault

        keys, secret = vault or Vault(store), None
        with store.read() as c:
            sub = saved_key(c, kind) if keys.configured else None
            if sub:
                secret = model_subscriptions.value_of(c, keys.cipher, sub)
        if not secret:
            raise J.JudgeError("unconfigured", "the company's saved API key is gone")
        return J.llm_decide(provider, str(secret), model, timeout=timeout)(state, questions, label, evidence=evidence)

    return J.marked(engine, model=model, provider=J.LLM_PROVIDERS[provider], own=kind)


def _openrouter_row(c: Any, settings: Any) -> Any:
    """The Assistant's own OpenRouter key, or None: one behind Tico's proxy signs nothing in, so it never counts."""
    from . import openrouter_key

    row = openrouter_key._current(c, settings.assistant_bot)
    return None if row is None or row["proxied"] else row


def _saved_kind(c: Any, settings: Any) -> str:
    """Which saved key answers now: a company API key's kind, else OpenRouter, else none."""
    found = saved_key(c)
    if found:
        return str(found["kind"])
    return OPENROUTER if _openrouter_row(c, settings) is not None else ""


def _openrouter_step(settings: Any, store: Any, vault: Any, timeout: float) -> Callable[..., Any]:
    """The engine for the company's OpenRouter key, read at each call as `_saved_step` does."""
    model = DEFAULT_MODELS[OPENROUTER]

    def engine(state: Any, questions: Any, label: str | None = None, evidence: bool = False) -> dict[str, Any]:
        from .credentials import Vault

        keys, secret = vault or Vault(store), None
        with store.read() as c:
            row = _openrouter_row(c, settings) if keys.configured else None
            if row is not None:
                secret = keys.cipher.decrypt(c, row)
        if not secret:
            raise J.JudgeError("unconfigured", "the company's OpenRouter key is gone")
        return J.llm_decide(OPENROUTER, str(secret), model, timeout=timeout)(state, questions, label, evidence=evidence)

    return J.marked(engine, model=model, provider=J.LLM_PROVIDERS[OPENROUTER], own=OPENROUTER)


def steps(settings: Any, store: Any, vault: Any, timeout: float) -> list[Any]:
    """The engines that could ask on the team's own model, each marked `own`; `live` picks the one that does."""
    if settings.rehearsal:
        return []
    choice = named(settings)
    if choice is not None:
        if choice.why:
            return []
        engine = J.llm_decide(
            choice.provider, choice.key, choice.model, base_url=choice.base_url or None, timeout=timeout
        )
        return [J.marked(engine, own=ENV)]
    if store is None:
        return []
    saved = [_saved_step(store, vault, kind, provider, timeout) for kind, provider in KEY_KINDS.items()]
    return [*saved, _openrouter_step(settings, store, vault, timeout)]


def live(candidates: list[Any], c: Any, settings: Any) -> list[Any]:
    """The one of `candidates` (each marked `own`) that can ask now, as a list: the environment's, else the one for the
    company's saved key."""
    if not candidates or candidates[0].own == ENV:
        return candidates[:1]
    kind = _saved_kind(c, settings)
    return [step for step in candidates if step.own == kind]


def ready(settings: Any, c: Any) -> bool:
    """Whether the team has a model of its own set up, whatever the month's spend or the provider's health says."""
    choice = named(settings)
    return not choice.why if choice else bool(_saved_kind(c, settings))


def label(step: Any) -> str:
    """How Settings names `step`: whose key or server answers, and the model. Never the address or the key."""
    if step.provider in J.LLM_PROVIDERS.values():
        return f"Own {step.provider} key ({step.model})"
    return f"{step.provider} ({step.model})"


def off_label(settings: Any) -> str:
    """Why Decide is off, in what turns it on."""
    choice = named(settings)
    if choice and choice.why:
        return f"Off ({choice.why})"
    return (
        "Off (add a company API key or an OpenRouter key in Settings > Providers, connect Tico Agent Tools or set "
        "TICO_DECIDE_PROVIDER)"
    )
