"""Human-readable text renderers for Contacts CLI commands."""

import json


def _entity_line(row):
    """One entity in a list: its id, name and status, and the link keys it has to us (customer_of ...)."""
    keys = " ".join(row.get("links_to_us") or [])
    return f"{row['id']}  {row['name']}  {row['status']}" + (f"  [{keys}]" if keys else "")


def contacts_text(fn, result):
    """`--text` for Contacts reads: a short summary, one line per entity, or a card. Any other command prints JSON."""
    if fn == "contacts self":
        lines = [result["name"] + (f" ({result['primary_domain']})" if result.get("primary_domain") else "")]
        if result.get("operates_in"):
            lines.append("operates in: " + ", ".join(place["name"] for place in result["operates_in"]))
        lines.append(
            "obligations: " + ("none yet" if not result.get("obligations") else str(len(result["obligations"])))
        )
        return "\n".join(lines)
    if fn == "contacts find":
        lines = [_entity_line(row) for row in result.get("rows", [])] or ["(none you can see)"]
        if result.get("next"):
            lines.append(f"more: --after {result['next']}")
        return "\n".join(lines)
    if fn == "contacts get":
        if result.get("ambiguous"):
            return f"{result['ref']} matches {len(result['matches'])} entities; name one by id:\n" + "\n".join(
                _entity_line(row) for row in result["matches"]
            )
        lines = [f"{result['name']} ({result['type']}) {result['id']}"]
        for key, value in sorted(result.get("values", {}).items()):
            for item in value if isinstance(value, list) else [value]:
                lines.append(f"  {key}: {item['value']} (from {item['source_type']}, {str(item['updated_at'])[:10]})")
        for link in result.get("links", []):
            lines.append(f"  {link['link_key']}: {link['other_name']} ({link['other_type']})")
        for ref in result.get("refs", []):
            lines.append(f"  in {ref['system']}: {ref['external_type']} {ref['external_id']}")
        for note in result.get("notes", []):
            lines.append(f"  note ({note['audience']}, {note['author_key']}): {note['body']}")
        return "\n".join(lines)
    return json.dumps(result, indent=2)
