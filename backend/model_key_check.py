"""Check pasted keys with the provider's read-only Models API."""

from typing import Literal

import httpx

from . import tool_services

KeyCheck = Literal["accepted", "refused", "unchecked"]
UNCHECKED = "API key saved. Tico could not check it yet."


def probe(kind: str, secret: str, transport: httpx.BaseTransport | None = None) -> KeyCheck:
    service = kind.removesuffix("_key")
    spec = tool_services.SERVICES[service]
    url = spec["base_url"] + spec["check_path"]
    auth, _ = tool_services.apply_auth(spec["auth_scheme"], secret)
    headers = {**tool_services.check_headers(service), **auth}
    try:
        with httpx.Client(timeout=3.0, trust_env=False, transport=transport) as client:
            response = client.get(url, headers=headers, params={"limit": 1} if service == "anthropic" else None)
        if response.status_code == 200:
            return "accepted"
        if response.status_code == 401:
            payload = response.json()
            error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(error, dict) and (
                (kind == "anthropic_key" and error.get("type") == "authentication_error")
                or (kind == "openai_key" and error.get("code") == "invalid_api_key")
            ):
                return "refused"
    except (httpx.RequestError, ValueError):
        pass
    return "unchecked"
