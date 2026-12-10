"""Human-readable text renderers for Brand and Contacts CLI commands."""

import json


def _plain(value, indent=""):
    """Any JSON value as indented `key: value` lines, empty fields left out."""
    if isinstance(value, dict):
        lines = []
        for k, v in value.items():
            if v in (None, "", [], {}):
                continue
            if isinstance(v, (dict, list)):
                lines += [f"{indent}{k}:", *_plain(v, indent + "  ")]
            else:
                lines.append(f"{indent}{k}: {v}")
        return lines
    if isinstance(value, list):
        lines = []
        for v in value:
            if isinstance(v, (dict, list)):
                inner = _plain(v, indent + "  ")
                lines += [indent + "- " + inner[0].lstrip(), *inner[1:]] if inner else []
            else:
                lines.append(f"{indent}- {v}")
        return lines
    return [f"{indent}{value}"]


def brand_text(fn, result):
    """`tico brand ...` for a person: the summary as text, a check's hits one a line, the rest as indented lines.
    `--json` prints the API response instead."""
    if not isinstance(result, dict):
        return "\n".join(_plain(result))
    if fn == "brand summary":
        return result.get("text") or "Nothing published yet."
    if fn == "brand check":
        hits = result.get("hits") or []
        if not hits:
            return f"No hits against brand v{result.get('n', 0)}." if result.get("n") else "No brand published yet."
        return "\n".join(
            f"{h['level']}: {h['kind']} \"{h['match']}\" at {h['index']}" + (f" ({h['rule']})" if h.get("rule") else "")
            for h in hits
        )
    return "\n".join(_plain(result)) or "Nothing yet."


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
