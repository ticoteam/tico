"""The company's OpenRouter key, pasted once in Settings > Providers or the first run.

It is an ordinary key in Library > Apps, held by the Assistant: agents sign in to OpenRouter with the key itself, so each
other agent is given it there. Nothing here is stored anywhere else."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import Field, SecretStr

from . import api_tools, readiness
from . import tool_access as TA
from .credentials import CredentialWrite, granted, signed_in_person
from .models import Contract
from .store import Problem

if TYPE_CHECKING:
    from .credentials import Vault

ENV = "OPENROUTER_API_KEY"
PREFIX = "sk-or-"


class OpenRouterKey(Contract):
    secret: SecretStr = Field(max_length=4096)


def connected(c: Any, assistant: str) -> bool:
    """Whether the Assistant's own runs get the key."""
    return ENV in readiness._held(c, assistant)


def require_admin(auth: Any, who: Any) -> None:
    if not signed_in_person(who, allow_personal_token=True) or not auth.bot_admin(who):
        raise Problem("forbidden", "An owner or admin connects OpenRouter themselves in Settings > Providers", 403)


def _current(c: Any, assistant: str) -> Any:
    """The key the Assistant holds, or None. Another agent's own OpenRouter key is never this one."""
    held = granted(c, "bot:" + assistant)
    rows = c.execute(
        "SELECT * FROM credentials WHERE env=? AND ciphertext IS NOT NULL ORDER BY created_at,id", (ENV,)
    ).fetchall()
    return next((row for row in rows if row["id"] in held), None)


def save(c: Any, who: Any, vault: Vault, assistant: str, body: OpenRouterKey) -> dict[str, bool]:
    """Replace the Assistant's key, or store a first one and give it to the Assistant, which turns OpenRouter on and
    starts a waiting first run (backend/onboarding.py key_granted)."""
    text = body.secret.get_secret_value().strip()
    if not text.startswith(PREFIX) or any(ch.isspace() for ch in text):
        raise Problem("secret", f"An OpenRouter API key starts with {PREFIX}", 422)
    value, key = SecretStr(text), _current(c, assistant)
    if key is None:
        tool = api_tools.create_tool(
            c, who, api_tools.ToolCreate(name="OpenRouter", service="openrouter"), vault.admins, vault
        )["id"]
        api_tools.add_key(c, who, vault, tool, api_tools.KeyCreate(name="Key", value=value, env=ENV))
        api_tools.set_level(c, who, vault, tool, "bot:" + assistant, "read")
    elif key["tool_id"]:
        api_tools.update_key(c, who, vault, key["tool_id"], key["id"], api_tools.KeyUpdate(value=value))
    else:  # stored by its name alone (`tico credential add`), on no app
        fields = {name: key[name] for name in ("name", "username", "kind", "env", "source")}
        vault.write(c, who, CredentialWrite(**fields, secret=value, expected_revision=key["revision"]), key["id"])
    if not connected(c, assistant):  # its app hands runs a proxy token, which OpenRouter refuses
        raise Problem(
            "proxied",
            "Tico's OpenRouter key is kept behind Tico's proxy, so no model can use it. Delete it in Library > Apps, "
            "then paste it here",
            409,
        )
    return {"openrouter_connected": True}


def remove(c: Any, who: Any, vault: Vault, assistant: str) -> dict[str, bool]:
    """Delete the Assistant's key for every agent given it, and its app when that was the app's only key."""
    key = _current(c, assistant)
    if key is None:
        raise Problem("not_found", "OpenRouter is not connected", 404)
    if not key["tool_id"]:
        TA.require(c, who, TA.key(key["id"]), action=TA.DELETE, admins=vault.admins, auth=vault.auth)
        api_tools._drop_key(c, who, key["id"])
    elif c.execute("SELECT count(*) FROM credentials WHERE tool_id=?", (key["tool_id"],)).fetchone()[0] == 1:
        api_tools.delete_tool(c, who, key["tool_id"], vault.admins)
    else:
        api_tools.delete_key(c, who, vault, key["tool_id"], key["id"])
    return {"openrouter_connected": False}
