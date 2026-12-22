"""The company's OpenRouter key, pasted once in Settings > Providers or the first run.

It is an ordinary key in Library > Apps, held by the Assistant: agents sign in to OpenRouter with the key itself, so each
other agent is given it there. Nothing here is stored anywhere else."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import Field, SecretStr

from . import api_tools, readiness
from . import tool_access as TA
from .credentials import CredentialWrite, explicitly_granted
from .models import Contract
from .store import Problem

if TYPE_CHECKING:
    from .credentials import Vault

ENV = "OPENROUTER_API_KEY"
PREFIX = "sk-or-"
SHORTEST = 8  # the prefix alone is no key


class OpenRouterKey(Contract):
    secret: SecretStr = Field(max_length=4096)


def connected(c: Any, assistant: str) -> bool:
    """Whether the Assistant's own runs get the key."""
    return ENV in readiness._held(c, assistant)


def require_admin(auth: Any, who: Any) -> None:
    if not who.is_person_self() or not auth.bot_admin(who):
        raise Problem("forbidden", "An owner or admin connects OpenRouter themselves in Settings > Providers", 403)


def _current(c: Any, assistant: str) -> Any:
    """The key given to the Assistant itself, or None: one its runs get as it is ahead of one behind Tico's proxy
    (`proxied`). Neither another agent's own key nor one it only reads because everyone can is ever this one."""
    held = explicitly_granted(c, "bot:" + assistant)
    rows = c.execute(
        "SELECT k.*,coalesce(t.delivery='proxy',0) AS proxied FROM credentials k LEFT JOIN tools t ON t.id=k.tool_id "
        "WHERE k.env=? AND k.ciphertext IS NOT NULL ORDER BY proxied,k.created_at,k.id",
        (ENV,),
    ).fetchall()
    return next((row for row in rows if row["id"] in held), None)


def save(c: Any, who: Any, vault: Vault, assistant: str, body: OpenRouterKey) -> dict[str, bool]:
    """Replace the Assistant's key, or store a first one and give it to the Assistant, which turns OpenRouter on and
    starts a waiting first run (backend/onboarding.py key_granted)."""
    text = body.secret.get_secret_value().strip()
    if len(text) < SHORTEST or not text.startswith(PREFIX) or any(ch.isspace() for ch in text):
        raise Problem("secret", f"Paste the whole OpenRouter API key. It starts with {PREFIX}", 422)
    value, key = SecretStr(text), _current(c, assistant)
    if key is not None and key["proxied"]:  # a run gets a proxy token for it, which OpenRouter refuses
        raise Problem(
            "proxied",
            "Tico's OpenRouter key is kept behind Tico's proxy, so no model can use it. Delete it in Library > Apps, "
            "then paste it here",
            409,
        )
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
    return {"openrouter_connected": connected(c, assistant)}


def remove(c: Any, who: Any, vault: Vault, assistant: str) -> dict[str, bool]:
    """Delete the Assistant's key for every agent given it, and its app when that was the app's only key. With no
    key that connects OpenRouter there is nothing to do: one behind Tico's proxy stays."""
    key = _current(c, assistant)
    if key is None or key["proxied"]:
        return {"openrouter_connected": connected(c, assistant)}
    if not key["tool_id"]:
        TA.require(c, who, TA.key(key["id"]), action=TA.DELETE, admins=vault.admins, auth=vault.auth)
        api_tools._drop_key(c, who, key["id"])
    elif c.execute("SELECT count(*) FROM credentials WHERE tool_id=?", (key["tool_id"],)).fetchone()[0] == 1:
        api_tools.delete_tool(c, who, key["tool_id"], vault.admins)
    else:
        api_tools.delete_key(c, who, vault, key["tool_id"], key["id"])
    return {"openrouter_connected": connected(c, assistant)}
