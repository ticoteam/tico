"""The public API's compatibility gate (scripts/check_api_contract.py), its split from the runner wire, and the headers
a deprecated operation answers with. Releases are made-up directories: nothing here reaches GitHub."""

import copy
import datetime
import json
from pathlib import Path
import tempfile

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend import api_deprecation, api_routing, openapi_v2
from backend.api_contract import DEPRECATED_AT, SUNSET, api_v2
from scripts import check_api_contract as A
from scripts import release_baselines as RB

TODAY = datetime.date(2027, 3, 1)
MISSING = object()  # a release without its openapi-v2.json
THINGS, THING = "/api/v2/things", "/api/v2/things/{thing}"


def day(offset):
    return (TODAY + datetime.timedelta(offset)).isoformat()


def ref(name):
    return {"$ref": "#/components/schemas/" + name}


def answers(schema, code="200"):
    return {code: {"description": "OK", "content": {"application/json": {"schema": schema}}}}


def document():
    """A small API: a list with a filter, a create with a body, one read whose answer holds itself."""
    return {
        "openapi": "3.1.0",
        "paths": {
            THINGS: {
                "get": {
                    "parameters": [{"name": "limit", "in": "query", "schema": {"type": "integer", "maximum": 200}}],
                    "responses": answers({"type": "array", "items": ref("Thing")}),
                },
                "post": {
                    "requestBody": {"required": True, "content": {"application/json": {"schema": ref("NewThing")}}},
                    "responses": answers(ref("Thing")),
                },
            },
            THING: {
                "get": {
                    "parameters": [{"name": "thing", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": answers(ref("Thing")),
                },
            },
        },
        "components": {
            "schemas": {
                "Thing": {
                    "type": "object",
                    "required": ["id", "state"],
                    "properties": {
                        "id": {"type": "string"},
                        "state": {"type": "string", "enum": ["open", "done"]},
                        "note": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                        "parent": {"anyOf": [ref("Thing"), {"type": "null"}]},
                    },
                },
                "NewThing": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["title"],
                    "properties": {
                        "title": {"type": "string", "maxLength": 200},
                        "kind": {"type": "string", "enum": ["task", "note"]},
                    },
                },
            }
        },
    }


def edited(edit, base=None):
    new = copy.deepcopy(base or document())
    edit(new["paths"], new["components"]["schemas"])
    return new


def deprecated(sunset=None, base=None):
    def edit(paths, _):
        paths[THING]["get"].update({"deprecated": True, **({SUNSET: sunset} if sunset else {})})

    return edited(edit, base)


@pytest.fixture
def gate(tmp_path, monkeypatch, capsys):
    """gate(new, released, base, retired): the command's exit code and what it prints, on TODAY."""

    load_retired = A.load_retired

    def run(new, released=None, base=None, retired=(), today=TODAY):
        releases = Path(tempfile.mkdtemp(dir=tmp_path))
        if released is not None:
            (releases / "0.7.0").mkdir()
            if released is not MISSING:
                (releases / "0.7.0" / RB.API_ASSET).write_text(json.dumps(released))
        (tmp_path / "retired.json").write_text(json.dumps({"operations": list(retired)}))
        monkeypatch.setattr(A, "load_retired", lambda: load_retired(tmp_path / "retired.json"))
        argv = ["--baselines-dir", str(releases)]
        if base is not None:
            (tmp_path / "base.json").write_text(json.dumps(base))
            argv += ["--base-spec", str(tmp_path / "base.json")]
        code = A.main(argv, new=new, today=today)
        return code, capsys.readouterr().out

    return run


def test_before_the_first_release_there_is_nothing_to_break_and_after_it_a_missing_document_fails(gate):
    code, out = gate(document())
    assert code == 0 and "bootstrap" in out
    code, out = gate(document(), released=MISSING)
    assert code == 2 and "release 0.7.0 has no openapi-v2.json" in out


def test_additions_are_compatible(gate):
    def edit(paths, schemas):
        paths["/api/v2/more"] = {"get": {"responses": answers({"type": "object"})}}
        paths[THINGS]["get"]["parameters"].append({"name": "q", "in": "query", "schema": {"type": "string"}})
        paths["/api/v2/things/{id}"] = paths.pop(THING)  # what a place in the path is called is not the contract
        paths["/api/v2/things/{id}"]["get"]["parameters"][0]["name"] = "id"
        schemas["Thing"]["properties"].update(extra={"type": "string"})
        schemas["Thing"]["properties"]["state"]["enum"].append("held")
        schemas["Thing"]["required"].append("extra")
        schemas["NewThing"]["properties"].update(due={"type": "string"})
        schemas["NewThing"]["properties"]["title"]["maxLength"] = 400

    assert gate(edited(edit), document()) == (0, "0.7.0: compatible\n")


def drop(paths, _):
    del paths[THING]


def gone(paths, _):
    responses = paths[THING]["get"]["responses"]
    responses["410"] = responses.pop("200")


def new_parameter(paths, _):
    paths[THINGS]["get"]["parameters"].append(
        {"name": "team", "in": "query", "required": True, "schema": {"type": "string"}}
    )


def new_field(_, schemas):
    schemas["NewThing"]["properties"]["team"] = {"type": "string"}
    schemas["NewThing"]["required"].append("team")


def smaller_limit(_, schemas):
    schemas["NewThing"]["properties"]["title"]["maxLength"] = 100


def fewer_values(_, schemas):
    schemas["NewThing"]["properties"]["kind"]["enum"].remove("note")


def field_gone(_, schemas):
    del schemas["Thing"]["properties"]["note"]


def field_optional(_, schemas):
    schemas["Thing"]["required"].remove("state")


def field_nullable(_, schemas):
    schemas["Thing"]["properties"]["id"] = {"type": ["string", "null"]}


@pytest.mark.parametrize(
    ("edit", "says"),
    [
        (drop, "GET /api/v2/things/{thing}: is gone"),
        (gone, "GET /api/v2/things/{thing}: answers no success any more"),
        (new_parameter, "query parameter team: is newly required"),
        (new_field, "request body team: is newly required"),
        (smaller_limit, "request body title: maxLength is 100, was 200"),
        (fewer_values, "request body kind: no longer takes ['note']"),
        (field_gone, "200 answer note: was removed"),
        (field_optional, "200 answer state: is no longer always there"),
        (field_nullable, "200 answer id: was string, is null"),
    ],
)
def test_a_change_that_breaks_a_client_fails(gate, edit, says):
    code, out = gate(edited(edit), document(), base=document())
    assert code == 1 and says in out


def tagged(field, value, **more):
    """An object variant told apart by `field`, as LetterOut's are by `redacted`."""
    properties = {"id": {"type": "string"}, field: {"enum": [value]}, **more}
    return {"type": "object", "required": sorted(properties), "properties": properties, "additionalProperties": False}


def answering(*variants):
    return edited(lambda _, schemas: schemas.update(Thing={"oneOf": [*variants, {"type": "null"}]}))


def taking(schema):
    return edited(lambda _, schemas: schemas.update(NewThing=schema))


TEXT = {"type": "string"}


def test_an_answer_variant_is_held_to_the_variant_its_tag_names(gate):
    """A letter without its recipient has the shape of a redacted letter, but does not say it is one."""
    metadata = tagged("redacted", True)
    released = answering(tagged("redacted", False, recipient=TEXT), metadata)
    code, out = gate(answering(tagged("redacted", False), metadata), released)
    assert code == 1 and "200 answer recipient: was removed" in out
    # Nor does it by taking both values, or by no longer saying which it is.
    both = tagged("redacted", False)
    for value in ({"enum": [False, True]}, {"type": "boolean"}):
        both["properties"]["redacted"] = value
        code, out = gate(answering(both, metadata), released)
        assert code == 1 and "recipient: was removed" in out
    code, out = gate(answering(tagged("redacted", "partly"), metadata), released)
    assert code == 1 and "redacted: no longer answers false" in out


def test_a_new_value_or_variant_of_a_tagged_answer_is_an_addition(gate):
    a, b = (tagged("kind", kind, state={"enum": ["open"]}) for kind in "ab")
    b["properties"]["state"] = {"enum": ["shut"]}
    released = answering(a, b)
    more = copy.deepcopy(a)
    more["properties"]["state"]["enum"].append("shut")  # b's value, still on a letter that says it is an a
    assert gate(answering(more, b), released)[0] == 0
    assert gate(answering(a, b, tagged("kind", "c", state={"enum": ["open"]})), released)[0] == 0
    assert gate(answering(a), released)[0] == 0


@pytest.mark.parametrize(
    ("was", "now", "lost"),
    [
        ({"enum": [True]}, {"enum": [False]}, "no longer answers true"),  # PersonalTokenRevoked.revoked
        ({"const": True}, {"const": False}, "no longer answers true"),
        ({"enum": [True]}, {"enum": [1]}, "was boolean, is integer"),
        ({"enum": [0]}, {"enum": [False]}, "was integer, is boolean"),
        ({"enum": ["open", "done"]}, {"enum": ["open"]}, 'no longer answers "done"'),
        ({"enum": ["open", "done"]}, {"enum": ["open", "shut"]}, 'no longer answers "done"'),
        ({"enum": [True]}, {"enum": [False, True]}, None),
        ({"enum": [True]}, {"type": "boolean"}, None),
        ({"enum": [1]}, {"enum": [1.0, 2]}, None),
        ({"type": ["string", "null"], "enum": ["open", None]}, {"type": "string", "enum": ["open"]}, None),
        ({"enum": ["open", "done"]}, {"oneOf": [{"enum": ["open"]}, {"enum": ["done"]}]}, None),
    ],
)
def test_an_answer_keeps_every_value_it_listed(gate, was, now, lost):
    def revoked(value):
        thing = {"type": "object", "required": ["revoked"], "properties": {"revoked": value}}
        return edited(lambda _, schemas: schemas.update(Thing=thing))

    code, out = gate(revoked(now), revoked(was))
    assert code == (1 if lost else 0), out
    if lost:
        assert "200 answer revoked: " + lost in out


def test_one_answer_can_become_several_that_keep_its_values(gate):
    def one_of(*variants):
        return edited(lambda _, schemas: schemas.update(Thing={"oneOf": [*variants]}))

    a, b, c = (tagged("kind", kind) for kind in "abc")
    either = copy.deepcopy(a)
    either["properties"]["kind"] = {"enum": ["a", "b"]}
    assert gate(one_of(a, b), one_of(either))[0] == 0
    assert gate(one_of(a, c), one_of(a))[0] == 0
    for new, old in (((c,), a), ((b, c), a), ((a, c), either)):
        code, out = gate(one_of(*new), one_of(old))
        assert code == 1 and "kind: no longer answers" in out


@pytest.mark.parametrize(
    ("keyword", "was", "now"),
    [
        ("pattern", "^(all|pages|files)$", "^(pages|files)$"),
        ("not", {"required": ["ids"]}, {"anyOf": [{"required": ["ids"]}, {"required": ["label"]}]}),
    ],
)
def test_a_new_or_changed_request_pattern_or_not_fails(gate, keyword, was, now):
    plain = {"type": "string"} if keyword == "pattern" else {"type": "object", "properties": {"label": TEXT}}
    old, new = {**plain, keyword: was}, {**plain, keyword: now}
    for before, after in ((old, new), (plain, new)):
        code, out = gate(taking(after), taking(before))
        assert code == 1 and "request body: %s is " % keyword in out
    assert gate(taking(old), taking(old))[0] == 0
    assert gate(taking(plain), taking(old))[0] == 0  # refuses less

    def query(schema):
        return edited(lambda paths, _: paths[THINGS]["get"]["parameters"][0].update(schema=schema))

    assert gate(query(new), query(old))[0] == 1


def test_a_not_is_compared_with_what_its_references_say(gate):
    def refused(*fields):
        def edit(_, schemas):
            schemas.update(Refused={"required": [*fields]}, NewThing={"type": "object", "not": ref("Refused")})

        return edited(edit)

    code, out = gate(refused("label"), refused("ids"))
    assert code == 1 and "request body: not is" in out


def test_what_stands_beside_a_reference_counts_with_it(gate):
    def body(**beside):
        return edited(
            lambda paths, _: paths[THINGS]["post"]["requestBody"]["content"]["application/json"].update(
                schema={**ref("NewThing"), **beside}
            )
        )

    for beside, says in (
        ({"required": ["kind"]}, "request body kind: is newly required"),
        ({"properties": {"title": {"maxLength": 10}}}, "request body title: maxLength is 10, was 200"),
        ({"properties": {"kind": {"enum": ["task"]}}}, "request body kind: no longer takes ['note']"),
        ({"not": {"required": ["kind"]}}, "request body: not is"),
        ({"allOf": [{"required": ["kind"]}]}, "request body kind: is newly required"),
    ):
        code, out = gate(body(**beside), document())
        assert code == 1 and says in out
        assert gate(document(), body(**beside))[0] == 0
    assert gate(body(description="A thing to make", default={}), document())[0] == 0

    # On an answer it is a promise, so taking it away breaks.
    def answer(**beside):
        return edited(lambda paths, _: paths[THING]["get"].update(responses=answers({**ref("Thing"), **beside})))

    code, out = gate(document(), answer(required=["note"]))
    assert code == 1 and "200 answer note: is no longer always there" in out
    # A reference to a reference keeps what each says.
    chain = edited(lambda _, schemas: schemas.update(Made=schemas["NewThing"], NewThing={**ref("Made")}))
    assert gate(chain, document())[0] == 0
    chain["components"]["schemas"]["NewThing"]["required"] = ["kind"]
    assert gate(chain, document())[0] == 1


def test_a_schema_that_holds_itself_beside_a_reference_is_compared(gate):
    def nested(kind):
        def edit(_, schemas):
            child = {"properties": {"child": {**ref("Thing"), "required": ["child"]}, "kind": {"type": kind}}}
            schemas["Thing"] = {"allOf": [ref("Base"), child]}
            schemas["Base"] = {"type": "object", "properties": {"child": ref("Base"), "id": TEXT}}

        return edited(edit)

    assert gate(nested("string"), nested("string"))[0] == 0
    code, out = gate(nested("integer"), nested("string"))
    assert code == 1 and "kind: was string, is integer" in out


def test_only_the_change_that_adds_a_short_notice_fails(gate):
    """The 60 days are counted once, when a change adds the date. The day after it merges the notice is 59 days, and
    every other pull request still passes, before and after the release that carries it."""
    short, enough = deprecated(day(59)), deprecated(day(60))
    code, out = gate(short, base=document())
    assert code == 1 and "less than 60 days away" in out
    assert gate(enough, base=document())[0] == 0
    code, out = gate(deprecated(), base=document())
    assert code == 1 and "is deprecated without a x-tico-sunset" in out
    later = TODAY + datetime.timedelta(50)
    assert gate(enough, base=enough, today=later)[0] == 0
    assert gate(enough, released=document(), base=enough, today=later)[0] == 0
    assert gate(enough, released=enough, base=enough, today=later)[0] == 0
    # An older deprecation without a date stays as it is, but giving it one is giving notice.
    assert gate(deprecated(), base=deprecated())[0] == 0
    assert gate(short, released=deprecated(), base=deprecated())[0] == 1


def test_a_released_sunset_never_moves_earlier(gate):
    released = deprecated(day(120))
    for new in (deprecated(day(90)), deprecated()):
        code, out = gate(new, released=released, base=released)
        assert code == 1 and "may not move earlier" in out
    assert gate(deprecated(day(150)), released=released, base=released)[0] == 0
    # Cancelled, then added again: the notice starts over.
    assert gate(document(), released=released, base=released)[0] == 0
    assert gate(deprecated(day(30)), released=document(), base=document())[0] == 1


def test_a_deprecation_cancelled_on_main_starts_its_notice_again_whatever_was_released(gate):
    for again, says in ((day(4), "less than 60 days away"), (None, "without a x-tico-sunset")):
        code, out = gate(deprecated(again), released=deprecated(again), base=document())
        assert code == 1 and says in out
        assert gate(deprecated(again), released=deprecated(again), base=deprecated(again))[0] == 0
    assert gate(deprecated(day(60)), released=deprecated(day(4)), base=document())[0] == 0


@pytest.mark.parametrize("edit", [drop, gone])
def test_an_operation_goes_only_after_its_released_sunset_and_listed(gate, edit):
    listed, new = ["GET " + THING], edited(edit)
    past = deprecated(day(-1))
    assert gate(new, released=past, base=past, retired=listed)[0] == 0
    code, out = gate(new, released=past, base=past)
    assert code == 1 and "retired.json does not list it" in out
    for released, why in ((deprecated(day(0)), "its sunset is"), (document(), "does not deprecate it")):
        code, out = gate(new, released=released, base=released, retired=listed)
        assert code == 1 and why in out


def test_a_retired_operation_does_not_still_work(gate):
    code, out = gate(document(), retired=["GET " + THING])
    assert code == 1 and "but still works" in out


def test_the_public_api_keeps_its_list_of_retired_operations():
    assert A.load_retired() == {"PUT /api/v2/computer-subscriptions"}


def test_a_route_is_never_both_public_and_the_runners():
    wire = json.loads(openapi_v2.RUNNER_WIRE.read_text())
    renew = {"paths": {"/api/v2/attempts/{attempt_id}/renew": {"post": {}}, THINGS: {"get": {}}}}
    assert openapi_v2.bucket_problems(renew, wire) == [
        "POST /api/v2/attempts/{attempt_id}/renew is both public (api_v2) and in the runner wire contract: "
        "it can be only one"
    ]
    del renew["paths"]["/api/v2/attempts/{attempt_id}/renew"]
    assert openapi_v2.bucket_problems(renew, wire) == []


@pytest.mark.parametrize(
    ("said", "problems"),
    [
        ({"deprecated": True, DEPRECATED_AT: "2027-04-01", SUNSET: "2027-06-30"}, []),
        ({"deprecated": True, DEPRECATED_AT: "2027-04-01"}, []),
        ({"deprecated": True, SUNSET: "2027-06-30"}, ["deprecated without x-tico-deprecated-at"]),
        ({DEPRECATED_AT: "2027-04-01"}, ["x-tico-deprecated-at without deprecated"]),
        (
            {"deprecated": True, DEPRECATED_AT: "2027-04-01", SUNSET: "next spring"},
            ["x-tico-sunset is not a date (YYYY-MM-DD)"],
        ),
        (
            {"deprecated": True, DEPRECATED_AT: "2027-04-01", SUNSET: "2027-03-01"},
            ["x-tico-sunset is before x-tico-deprecated-at"],
        ),
    ],
)
def test_a_deprecated_operation_declares_its_dates(said, problems):
    declared = edited(lambda paths, _: paths[THING]["get"].update(said))
    assert openapi_v2.deprecation_problems(declared) == ["%s: GET %s" % (problem, THING) for problem in problems]


def test_a_deprecated_operation_says_so_on_its_answers():
    router = api_routing.router()

    @router.get(
        THING,
        deprecated=True,
        **api_v2(
            "Tasks",
            "getThing",
            "One thing",
            "Thing",
            openapi_extra={DEPRECATED_AT: "2027-04-01", SUNSET: "2027-06-30"},
        ),
    )
    def thing(thing: str):
        return {"id": thing}

    @router.get(THINGS, **api_v2("Tasks", "listThings", "Every thing", "Things"))
    def things():
        return {"things": []}

    @router.get(
        "/api/v2/old",
        deprecated=True,
        **api_v2("Tasks", "getOld", "An old thing", "Thing", openapi_extra={DEPRECATED_AT: "2027-04-01"}),
    )
    def old():
        return {}

    @router.get("/api/internal", deprecated=True)
    def internal():
        return {}

    app = FastAPI()
    app.add_middleware(api_deprecation.DeprecationHeaders, routes=app.router)
    api_routing.include(app, router)  # after the middleware, as create_app adds its routes
    with TestClient(app) as client:
        found = client.get("/api/v2/things/one")
        assert found.json() == {"id": "one"}
        assert found.headers["Deprecation"] == "@1806537600"  # RFC 9745: a Structured Fields Date
        assert found.headers["Sunset"] == "Wed, 30 Jun 2027 00:00:00 GMT"
        undated = client.get("/api/v2/old").headers
        assert undated["Deprecation"] == "@1806537600" and "Sunset" not in undated
        for path in (THINGS, "/api/internal", "/api/v2/none"):
            headers = client.get(path).headers
            assert "Deprecation" not in headers and "Sunset" not in headers, path
