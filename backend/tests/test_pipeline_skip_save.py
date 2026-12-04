"""A stage's Skip this stage when saved inside the pipeline's own versioned save (pipeline_settings._write_skip_rules):
one transaction for the record and the rule, the rule as the editor read it, and no task moved on before the rule is
there.

Synthetic rows only (backend/tests/helpers/engine.py). Ana owns the fictional company.
"""

import pytest

from backend import pipeline_settings as PS
from backend import stage_rules as SR
from backend import stage_skips as SS
from backend import task_engine as E
from backend.store import H, Problem
from backend.tests.helpers import engine as X

OWNER = "bot:builder"
PERSON_OK = {"kind": "ok", "who_oks": "people_only"}
STAGES = (
    {"name": "Build", "owner": OWNER, "requirements": [{"kind": "owner_done"}, PERSON_OK]},
    {"name": "Review", "owner": OWNER, "requirements": [{"kind": "owner_done"}]},
    {"name": "Ship", "owner": OWNER, "requirements": [{"kind": "owner_done"}]},
)
BUILD, REVIEW = "flow-build", "flow-review"
QUESTION = "Is this a one-line copy fix with nothing to review?"


@pytest.fixture
def store(company):
    with company.transaction() as c:
        X.bot(c, "builder")
        X.pipeline(c, "flow", "Flow", STAGES)
    return company


def _record(c, **skips):
    """The pipeline as the editor reads it, with `skip_rule` set on the stages named (by id)."""
    rec = PS.read(c, "flow")
    for stage in rec["stages"]:
        if stage["id"] in skips:
            stage["skip_rule"] = skips[stage["id"]]
    return rec


def _without_person_ok(rec):
    build = next(s for s in rec["stages"] if s["id"] == BUILD)
    build["requirements"] = [r for r in build["requirements"] if r["kind"] != "ok"]
    return rec


def _rule(store, stage=REVIEW):
    with store.read() as c:
        return SS.rule_on(c, "flow", stage)


def _add_rule(store, question=QUESTION):
    with store.transaction() as c:
        fields = {"name": "Copy fixes", "pipeline_id": "flow", "stages": [REVIEW], "event": "enters", "jev": question}
        return SR.add(c, X.ANA, {**fields, "then": "skip"})


def test_removing_a_gate_and_adding_a_skip_in_one_save_holds_the_task_for_the_verdict(store):
    with store.transaction() as c:
        row = X.new_task(c, OWNER, "Fix the typo on the pricing page", pipeline_id="flow")
        X.say_done(c, row)
        assert E.advance(c, row["id"]) is None, "Person OK still holds it in Build"
        version = PS.read(c, "flow")["settings_version"]
    with store.transaction() as c:
        rec = _without_person_ok(_record(c, **{REVIEW: {"question": f" {QUESTION} "}}))
        PS.save(c, X.ANA, rec, version)
    with store.read() as c:
        rule = SS.rule_on(c, "flow", REVIEW)
        assert rule is not None and rule["jev"] == QUESTION and rule["name"] == "Skip Review"
        task = E.task(c, row["id"])
        assert task["stage_id"] == BUILD, "held for the skip verdict, not moved into Review before the rule existed"
        owed = c.execute("SELECT subject_id, verdict FROM task_verdicts WHERE task_id=?", (row["id"],)).fetchall()
        assert [tuple(r) for r in owed] == [(rule["id"], "pending")]
        visits = [r[0] for r in c.execute("SELECT stage_id FROM visits WHERE task_id=?", (row["id"],))]
        assert REVIEW not in visits


def test_a_stale_settings_version_saves_neither_the_record_nor_the_rule(store):
    rule = _add_rule(store)
    with store.read() as c:
        version = PS.read(c, "flow")["settings_version"]
    with pytest.raises(H.Refused, match="task_changed"):
        with store.transaction() as c:
            rec = _without_person_ok(_record(c, **{REVIEW: None}))
            PS.save(c, X.ANA, rec, version - 1 if version > 1 else version + 5)
    assert _rule(store)["id"] == rule["id"], "the rule is not retired when the record is refused"
    with store.read() as c:
        build = next(s for s in PS.read(c, "flow")["stages"] if s["id"] == BUILD)
        assert any(r["kind"] == "ok" for r in build["requirements"])


def test_a_rule_changed_since_it_was_read_refuses_the_whole_save(store):
    rule = _add_rule(store)
    with store.transaction() as c:
        SR.edit(c, X.ANA, rule["id"], {"jev": "Someone else's question"}, rule["revision"])
    with pytest.raises(Problem) as refused:
        with store.transaction() as c:
            seen = {"question": "Mine", "rule_id": rule["id"], "revision": rule["revision"]}
            PS.save(c, X.ANA, _without_person_ok(_record(c, **{REVIEW: seen})))
    assert refused.value.status == 409 and refused.value.code == "rule_changed"
    assert _rule(store)["jev"] == "Someone else's question", "their edit stands"
    with store.read() as c:
        build = next(s for s in PS.read(c, "flow")["stages"] if s["id"] == BUILD)
        assert any(r["kind"] == "ok" for r in build["requirements"]), "the record's change rolled back with it"


def test_a_rule_added_by_someone_else_is_not_overwritten_by_one_who_read_none(store):
    _add_rule(store, "Theirs")
    with pytest.raises(Problem) as refused:
        with store.transaction() as c:
            PS.save(c, X.ANA, _record(c, **{REVIEW: {"question": "Mine"}}))
    assert refused.value.code == "rule_changed"
    assert _rule(store)["jev"] == "Theirs"


def test_the_rule_as_read_is_changed_then_retired(store):
    rule = _add_rule(store)
    with store.transaction() as c:
        seen = {"question": "Only docs changed", "rule_id": rule["id"], "revision": rule["revision"]}
        PS.save(c, X.ANA, _record(c, **{REVIEW: seen}))
    changed = _rule(store)
    assert changed["id"] == rule["id"] and changed["jev"] == "Only docs changed"
    assert changed["revision"] == rule["revision"] + 1
    with store.transaction() as c:
        same = {"question": "Only docs changed", "rule_id": rule["id"], "revision": changed["revision"]}
        PS.save(c, X.ANA, _record(c, **{REVIEW: same}))
    assert _rule(store)["revision"] == changed["revision"], "the same question changes nothing"
    with store.transaction() as c:
        PS.save(
            c, X.ANA, _record(c, **{REVIEW: {"question": "", "rule_id": rule["id"], "revision": changed["revision"]}})
        )
    assert _rule(store) is None


def test_null_retires_whatever_rule_the_stage_has_and_left_out_keeps_it(store):
    _add_rule(store)
    with store.transaction() as c:
        PS.save(c, X.ANA, _record(c))
    assert _rule(store) is not None
    with store.transaction() as c:
        PS.save(c, X.ANA, _record(c, **{REVIEW: None}))
    assert _rule(store) is None
    with store.transaction() as c:
        PS.save(c, X.ANA, _record(c, **{REVIEW: None}))
    assert _rule(store) is None


def test_a_skip_beside_a_gate_it_cannot_pass_is_refused_with_the_record(store):
    with pytest.raises(Problem) as refused:
        with store.transaction() as c:
            PS.save(c, X.ANA, _record(c, **{BUILD: {"question": QUESTION}}))
    assert refused.value.status == 422 and PS.SKIP_CONFLICT in str(refused.value)
    assert _rule(store, BUILD) is None


def test_a_skip_on_a_new_stage_is_refused_until_the_stage_is_saved(store):
    with pytest.raises(Problem) as refused:
        with store.transaction() as c:
            rec = _record(c)
            rec["stages"].append({"name": "Polish", "side": False, "requirements": [], "skip_rule": {"question": "Q"}})
            PS.save(c, X.ANA, rec)
    assert refused.value.status == 422 and "saved main stage" in str(refused.value)


@pytest.mark.parametrize(
    ("given", "words"),
    [
        ("Skip it", "is a question, or null"),
        ({"question": "x" * (PS.SKIP_QUESTION_MAX + 1)}, "at most 1000 characters"),
        ({"question": "Q", "rule_id": "r1", "revision": 0}, "is a whole number"),
    ],
)
def test_a_malformed_skip_rule_is_refused(store, given, words):
    with pytest.raises(H.Refused, match=words):
        with store.transaction() as c:
            PS.save(c, X.ANA, _record(c, **{REVIEW: given}))
