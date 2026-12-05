"""No stage of Product or Engineering is left without an owner (docs/dev/pipelines-v3.md "Default pipelines", the ladder):
a role no bot fills goes up to the pipeline's manager, and a manager no bot fills to the General Manager, until the
role's bot appears (pipeline_settings.preset, _fill). A new company has none of the roles: setup makes only the
built-ins."""

from backend import bot_settings as BS
from backend import hubdb as H
from backend.tests.helpers.fresh_install import (  # noqa: F401
    booted,
    environment,
    machine,
    rows,
    signed_in,
)

TM = "general-manager"
PRODUCT = ("product-ideas", "product-spec", "product-spec-ok", "product-in-development", "product-validate")
ENGINEERING = (
    "engineering-on-deck",
    "engineering-build",
    "engineering-review-1",
    "engineering-fixes-1",
    "engineering-qa",
    "engineering-release",
)


def _no_roles(environment):
    """A new company set up in the app, so only the built-ins, then a computer."""
    api = environment()
    done = api.post("/api/v2/setup/complete", json={}, headers=signed_in())
    assert done.status_code == 200, done.text
    machine(api)
    return api


def _restart(environment):
    return environment(seed_roster=False)


def _staffing(api):
    """{pipeline: (manager, {work stage: owner})} for Product and Engineering, as bot slugs; an actor that names no bot
    that is not archived reads as None."""
    bots = {"bot:" + r["id"]: r["slug"] for r in rows(api, "SELECT id,slug FROM bots WHERE state<>'archived'")}
    out = {}
    for pid in ("product", "engineering"):
        manager = rows(api, "SELECT manager_id FROM pipelines WHERE id=?", (pid,))[0]["manager_id"]
        stages = rows(
            api,
            "SELECT id,owner FROM stages WHERE pipeline_id=? AND id NOT LIKE '%-done' AND id NOT LIKE '%-closed'",
            (pid,),
        )
        out[pid] = (bots.get(manager), {r["id"]: bots.get(r["owner"]) for r in stages})
    return out


def _expected(product=TM, engineering=TM, **roles):
    """Each pipeline's staffing: each role's stage its bot's, else the pipeline's manager's."""
    return {
        "product": (product, {**dict.fromkeys(PRODUCT, product), **{k: v for k, v in roles.items() if k in PRODUCT}}),
        "engineering": (
            engineering,
            {**dict.fromkeys(ENGINEERING, engineering), **{k: v for k, v in roles.items() if k in ENGINEERING}},
        ),
    }


def _no_roles_expected():
    return _expected()


def test_a_new_company_without_the_roles_has_no_ownerless_stage(environment):
    api = _no_roles(environment)
    assert _staffing(api) == _no_roles_expected()
    assert not rows(api, "SELECT 1 FROM pipelines WHERE preset='features'"), "the pair, and no Features"
    # Nothing is added to the company's team.
    assert not rows(
        api,
        "SELECT id FROM bots WHERE slug IN ('product-manager','engineering-manager','reviewer-1')",
    )


def test_a_second_start_changes_nothing(environment):
    api = _no_roles(environment)
    before = _staffing(api), rows(api, "SELECT id,settings_version FROM pipelines ORDER BY id")
    again = _restart(environment)
    assert (_staffing(again), rows(again, "SELECT id,settings_version FROM pipelines ORDER BY id")) == before


def test_a_half_staffed_company_is_staffed_on_its_next_start(environment):
    """A company whose Product lost its manager and its role stages' owners: the next start (complete_company, every
    start: pipeline_settings.ensure_presets) fills them, and the assignee's stages stay the assignee's."""
    api = _no_roles(environment)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE pipelines SET manager_id=NULL WHERE id IN ('product', 'engineering')")
        c.execute("UPDATE stages SET owner=NULL WHERE owner='bot:general-manager'")
    half = _staffing(api)
    assert half["engineering"][0] is None and set(half["engineering"][1].values()) == {None}
    assert _staffing(_restart(environment)) == _no_roles_expected()


def test_a_role_bot_that_appears_later_takes_its_stages_from_the_stand_in(environment):
    """A bot that names a role's template (an install's own, or one made before the catalog was cut) fills it."""
    api = _no_roles(environment)
    for slug, template in (("reviewer-1", "reviewer"), ("product-manager", "product-manager")):
        body = {"slug": slug, "display_name": slug, "description": "A role", "status": "active"}
        made = api.post("/api/v2/bots", json=body, headers={**signed_in(), "Idempotency-Key": slug})
        assert made.status_code == 200, made.text
        with api.app.state.store.transaction() as c:
            BS.update(c, H.resolve_bot(c, slug)["id"], {"template": template})
    # Product's stages go to the new manager until the Product Owner comes; Review takes its reviewer.
    assert _staffing(_restart(environment)) == _expected("product-manager", **{"engineering-review-1": "reviewer-1"})
