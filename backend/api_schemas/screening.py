# pyright: strict
"""The answers of the Screening routes (backend/openapi_v2.py gathers them)."""

from typing import Any

from ._base import SCHEMAS, items, obj

# The doors (backend/screening.py SOURCES) and what each does with a suspect item (MODES).
DOORS = ["webhook", "mail", "watcher", "document", "slack"]
_MODE: dict[str, Any] = {"type": "string", "enum": ["off", "warn", "hold"]}
# One mode per door, every door named and no other (a retired door's saved mode is not read back).
_MODES: dict[str, Any] = {
    "type": "object",
    "properties": {door: _MODE for door in DOORS},
    "required": DOORS,
    "additionalProperties": False,
}

SCHEMAS.update(
    {
        "ScreeningView": obj(
            {
                "modes": _MODES | {"description": "Each door's mode now; mail is never held (a saved hold reads warn)"},
                "defaults": _MODES | {"description": "The mode a door has until someone sets one"},
                "layers": obj(
                    {
                        "patterns": {"type": "boolean", "description": "The pattern check runs at every door"},
                        "model": {
                            "type": "boolean",
                            "description": "The decision model runs at every door (it also needs a model: `model`)",
                        },
                    }
                ),
                "sources": items(obj({"id": {"type": "string", "enum": DOORS}, "name": "s"})),
                "model": {"type": "boolean", "description": "Whether a decision model answers on this server"},
                "recent": items(
                    obj(
                        {
                            "at": "s",
                            "action": {"type": "string", "enum": ["held", "warned"]},
                            "source": {"type": ["string", "null"], "description": "The door it came in by"},
                            "score": {"type": ["number", "null"], "description": "The model's score; null: patterns"},
                            "kinds": items("s"),
                            "detector": "n",
                            "bot": "n",
                            "task": {"type": ["string", "null"], "description": "The task it went to, while it exists"},
                        }
                    )
                )
                | {"description": "The newest holds and warnings (at most 50), never their text"},
            }
        ),
    }
)
