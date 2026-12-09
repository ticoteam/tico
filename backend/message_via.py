"""Whose words a message is, by its refs.via (hubdb_messages writes it for anything not typed in the person's own session).

The person's own words: no `via`, or `"token"`, their personal API token (the `tico` CLI, MCP, a desktop script), which
writes exactly what they sent. Delegated: any other `via` ("assistant", "botops", "tools-owner", an automation): a bot
wrote it in their name, so it never carries their request, or a bot could instruct itself. `refs.assistant` is not a
`via`: every message a person sends in their own Assistant chat carries it.

This describes message authorship. The company rule for giving an explicit OK is checked separately by task_asks."""

OWN_VIA = (None, "", "token")


def is_delegated(refs) -> bool:
    """Whether a message's refs say a bot wrote it in the person's name (a `via` other than their own or their token)."""
    return isinstance(refs, dict) and refs.get("via") not in OWN_VIA
