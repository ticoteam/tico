"""Unit tests for the Contacts CLI text renderers (`clients/renderers.py`)."""

from clients import remotecli, renderers


def test_reexports_share_renderers_without_cycle():
    assert remotecli.contacts_text is renderers.contacts_text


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
