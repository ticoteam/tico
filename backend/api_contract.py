# pyright: strict
"""Put a route in the stable v2 contract (`GET /api/v2/openapi.json`, built by backend/openapi_v2.py) where it is
declared:

    @app.get("/api/v2/things", **api_v2("Things", "listThings", "The things a person can see", "ThingList"))

gives the operation its tag (a key of openapi_v2.TAGS), operationId and summary, and names its 200 answer: a TypedDict
from backend/api_answers/ (FastAPI writes its schema), or, for a tag not moved there yet, a name in openapi_v2.SCHEMAS
(None keeps what FastAPI says). A route without it is internal: absent from the document and free
to change in any release. What FastAPI cannot see in a handler (a body read by hand, an answer that is not JSON, the
errors it gives) is said here too, next to the route.
"""

from collections.abc import Mapping
from typing import Any, cast

# The openapi_extra key that marks a stable route and carries what api_v2 says about it; spec() removes it.
MARK = "x-tico-v2"


def ref(name: str) -> dict[str, str]:
    """A reference to the schema `name` in the document's components."""
    return {"$ref": "#/components/schemas/" + name}


def error(description: str) -> dict[str, Any]:
    """A response that is an error, {"error": {"code", "detail", "retryable", ...}}, under its own description."""
    return {"description": description, "content": {"application/json": {"schema": ref("Problem")}}}


# The 422 of a write a bot may ask through: a bot's task for a person can break the Task Creation Rule or its limit.
ASK_REFUSED = error(
    "ask_refused: a bot's task for a person breaks the Task Creation Rule or the person's task limit; "
    "detail gives the reason and fix. Nothing is created or changed; no quarantine "
    "or org-rule hold. Progress notes should be posted as updates."
)

# The 409 of a bot's ask a rule stops (backend/task_rule_gate.py `COVERS`): refused back, never held.
ASK_RULE_REFUSED = error(
    "task_rule: a bot's ask breaks a Block or Escalate rule of the company (an ask too long to check against one "
    "too); detail names the rule and how to fix it. Nothing is written or held, and it never counts toward quarantine."
)

# The Idempotency-Key note of a PUT whose handler never passes through Store.mutate.
KEYLESS = "Optional: this write does not check the header."


def api_v2(
    tag: str,
    operation_id: str,
    summary: str,
    answer: Any = None,
    *,
    description: str | None = None,
    parameters: dict[str, str] | None = None,
    request_body: dict[str, Any] | None = None,
    responses: Mapping[str, Mapping[str, Any] | None] | None = None,
    security: list[dict[str, list[str]]] | None = None,
    idempotency: str | None = None,
    openapi_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The route decorator's keyword arguments for one stable operation. The operationId goes in openapi_extra, not
    FastAPI's operation_id, which would also rename the route's generated schemas.

    answer: the 200 answer: a type from backend/api_answers/ (a TypedDict, or a list or union of them), given to FastAPI
        as the 200 response's model, which only the document reads (the handler's dict is still what fast_json encodes);
        a schema name in SCHEMAS; or the whole response object (bytes, CSV, a stream).
    description: the operation's description; the handler's docstring is never published.
    parameters: descriptions of FastAPI's parameters by name (a description given to Query() would reach the schema too).
    request_body: the body, for a handler that reads it by hand.
    responses: more responses by status code, over the 401 and 422 every signed-in operation has; None drops one. A
        response with a "model" (a type from backend/api_answers/) has FastAPI write that type's schema and the
        response's content refers to it, unless the response gives its own content (which may then name it with ref).
    security: [] for a route open without sign-in (it has no 401 or 422 either), or the schemes it takes instead.
    idempotency: for a /api/v2 write that does not need the Idempotency-Key header, what the header does instead.
    """
    model: Any = None if answer is None or isinstance(answer, (str, dict)) else answer
    described = cast("str | dict[str, Any] | None", None if model is not None else answer)
    typed: dict[int, dict[str, Any]] = {}  # the responses FastAPI describes from a model
    if responses is not None:
        kept: dict[str, Mapping[str, Any] | None] = {}
        for code, response in responses.items():
            if response is not None and "model" in response:
                typed[int(code)] = {"model": response["model"], "description": response["description"]}
                if "content" not in response:
                    continue  # FastAPI's response, which refers to the model, stands
                response = {key: value for key, value in response.items() if key != "model"}
            kept[code] = response
        responses = kept or None
    contract: dict[str, Any] = {
        key: value
        for key, value in (
            ("answer", described),
            ("description", description),
            ("parameters", parameters),
            ("request_body", request_body),
            ("responses", responses),
            ("security", security),
            ("idempotency", idempotency),
            ("typed", True if model is not None else None),  # the answer is FastAPI's 200 model
        )
        if value is not None
    }
    declared: dict[str, Any] = {
        "tags": [tag],
        "summary": summary,
        "openapi_extra": {**(openapi_extra or {}), "operationId": operation_id, MARK: contract},
    }
    if typed:
        declared["responses"] = typed
    if model is not None:
        declared["responses"] = {**typed, 200: {"model": model, "description": "OK"}}
        # Never a response model, even one FastAPI would infer from a `-> Answer` annotation: that validates and
        # re-encodes every answer, and the handler's dict must reach fast_json as it is.
        declared["response_model"] = None
    return declared
