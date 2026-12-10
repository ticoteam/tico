"""Unit tests for the Brand and Contacts CLI text renderers (`clients/renderers.py`)."""

import argparse

from clients import remotecli, renderers
from clients.commands import strategy


def test_reexports_and_strategy_helper_share_renderers_without_cycle():
    assert remotecli.contacts_text is renderers.contacts_text
    out = strategy._brand_text(argparse.Namespace(fn="brand summary"), {"text": "Clear voice."})
    assert out == "Clear voice."


def test_plain_helper():
    assert renderers._plain(
        {"a": 1, "empty": "", "none": None, "nested": {"k": "v"}, "items": ["x", {"m": 2}, {}]}
    ) == ["a: 1", "nested:", "  k: v", "items:", "  - x", "  - m: 2"]
    assert renderers._plain("scalar") == ["scalar"]
    assert renderers.brand_text("brand other", ["one", "two"]) == "- one\n- two"
    assert renderers.brand_text("brand other", {}) == "Nothing yet."


def test_brand_renderers():
    assert renderers.brand_text("brand summary", {}) == "Nothing published yet."
    assert renderers.brand_text("brand check", {"hits": [], "n": 0}) == "No brand published yet."
    assert renderers.brand_text("brand check", {"hits": [], "n": 3}) == "No hits against brand v3."
    hits = renderers.brand_text(
        "brand check",
        {"n": 3, "hits": [{"level": "warn", "kind": "word", "match": "synergy", "index": 5, "rule": "plain"}]},
    )
    assert hits == 'warn: word "synergy" at 5 (plain)'


def test_contacts_text():
    self_out = renderers.contacts_text(
        "contacts self",
        {"name": "Acme", "primary_domain": "acme.test", "operates_in": [{"name": "US"}], "obligations": [{"id": "o1"}]},
    )
    assert self_out == "Acme (acme.test)\noperates in: US\nobligations: 1"

    find_out = renderers.contacts_text(
        "contacts find",
        {"rows": [{"id": "e1", "name": "Beta", "status": "active", "links_to_us": ["customer_of"]}], "next": "tok"},
    )
    assert find_out == "e1  Beta  active  [customer_of]\nmore: --after tok"
    assert renderers.contacts_text("contacts find", {"rows": []}) == "(none you can see)"

    get_out = renderers.contacts_text(
        "contacts get",
        {
            "id": "e1",
            "name": "Beta",
            "type": "company",
            "values": {"domain": {"value": "beta.test", "source_type": "manual", "updated_at": "2026-11-01T00:00:00Z"}},
            "links": [{"link_key": "customer_of", "other_name": "Acme", "other_type": "company"}],
            "refs": [{"system": "crm", "external_type": "org", "external_id": "42"}],
            "notes": [{"audience": "team", "author_key": "ana", "body": "VIP"}],
        },
    )
    assert "Beta (company) e1" in get_out and "note (team, ana): VIP" in get_out

    amb = renderers.contacts_text(
        "contacts get",
        {"ambiguous": True, "ref": "Beta", "matches": [{"id": "e1", "name": "Beta", "status": "active"}]},
    )
    assert "Beta matches 1 entities" in amb

    assert '"ok": true' in renderers.contacts_text("contacts other", {"ok": True})
