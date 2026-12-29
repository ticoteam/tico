"""A preset's wording follows the preset on an upgrade where nobody edited it, and an Engineering pipeline made before QA
had a stage of its own gets it, once: backend/migrations/20261206083042_pipeline_preset_wording_and_qa.py. A start
(`pipeline_settings.ensure_presets`) never rewrites wording. A changed preset line keeps its old text in a migration's
PRESET_EARLIER, or a company still on that text would keep it.

The texts every preset shipped with are recorded, hashed, in backend/tests/fixtures/shipped_preset_texts.json. After
changing a preset line, add the text it had to the PRESET_EARLIER of a new migration that moves the companies still on
it, then run `python -m backend.tests.test_preset_texts --write`.

Synthetic rows only (backend/tests/helpers/engine.py): the fictional company, where Ana owns it, and its role bots.
"""

import copy
import hashlib
import importlib
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from backend import answers as A
from backend import migrations
from backend import never_stuck as N
from backend import pipeline_settings as PS
from backend import task_engine as E
from backend import task_requirements as R
from backend.hubdb_core import TICO_ACTOR
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.migrations import at_floor
from backend.tests.helpers.product_engineering_presets import WORDING, _answers, _team, legacy_pair

SHIPPED = Path(__file__).parent / "fixtures" / "shipped_preset_texts.json"
ANA = X.ANA
EARLIER = WORDING.PRESET_EARLIER
REVIEW_RC3 = WORDING.REVIEW_RC3
FIXES_2_RUBRIC_RC3 = EARLIER["engineering-qa/page/rubric"][-2]
FIXES_2_PURPOSE_RC3 = EARLIER["engineering-fixes-2/purpose"][-2]
MERGE_PURPOSE_RC3 = EARLIER["engineering-merge/purpose"][-1]
MIGRATION = WORDING.__name__.rpartition(".")[2]


def _hash(text):
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()[:16]


def _texts(key):
    """Every line of wording a preset ships now, by where it sits: `<pipeline>/goal`, `<stage>/purpose`,
    `<stage>/<requirement>/line` and `<stage>/<requirement>/rubric`."""
    record = PS.PRESETS[key]
    out = {f"{record['id']}/goal": str(record["goal"])}
    for stage in record["stages"]:
        out[f"{stage['id']}/purpose"] = str(stage["purpose"])
        for req in stage["requirements"]:
            at = f"{stage['id']}/{WORDING.requirement_key(req)}"
            if req.get("line"):
                out[f"{at}/line"] = str(req["line"])
            if isinstance((req.get("settings") or {}).get("rubric"), str):
                out[f"{at}/rubric"] = req["settings"]["rubric"]
    return out


def _now():
    """Every preset line by where it sits. Product's lines are under `features:`: it has the ids of the pair's Product
    it replaced (`product/goal`, `product-spec/purpose`), whose own lines keep their paths."""
    return {
        f"{key}:{path}" if key == PS.FEATURES else path: text
        for key in PS.PRESETS
        for path, text in _texts(key).items()
    }


def _earlier():
    """Every earlier preset text a migration moves a company's unedited line on from: each `PRESET_EARLIER`."""
    out: dict[str, tuple[str, ...]] = {}
    for path in sorted(migrations.DIRECTORY.glob("[0-9]*.py")):
        if "PRESET_EARLIER" in path.read_text(encoding="utf-8"):
            for where, texts in importlib.import_module(f"backend.migrations.{path.stem}").PRESET_EARLIER.items():
                out[where] = (*out.get(where, ()), *texts)
    return out


def _lost(shipped, now):
    """The lines whose shipped text changed without that text going into a migration's PRESET_EARLIER."""
    earlier = _earlier()
    return sorted(
        path
        for path, digest in shipped.items()
        if path in now
        and _hash(now[path]) != digest
        and not any(_hash(old) == digest for old in earlier.get(path.rpartition(":")[2], ()))
    )


def _upgrade(c):
    """A start on this release of a company made before it: the migration, then the start's presets."""
    WORDING.up(c)
    PS.ensure_presets(c)


def _apply(company):
    """The upgrade's start as the server runs it: the migration runner on a plain connection (no row factory), with
    this migration not yet recorded."""
    with company.transaction() as c:
        c.execute("DELETE FROM schema_migrations WHERE version=?", (MIGRATION,))
    with closing(sqlite3.connect(company.settings.db_path, isolation_level=None)) as conn:
        migrations.apply(conn)
        assert conn.execute("SELECT 1 FROM schema_migrations WHERE version=?", (MIGRATION,)).fetchone()


# ----------------------------------------------------------------------------- an upgrade
@pytest.fixture
def c(company):
    with company.transaction() as conn:
        _team(conn)
        _answers(conn, software="yes")
        legacy_pair(conn)  # an upgrade: a company set up before 0.6 keeps the pair, and its wording follows the presets
        _upgrade(conn)
        yield conn


def _rubric(c, stage_id, text):
    c.execute(
        "UPDATE requirements SET settings=json_set(settings, '$.rubric', ?) "
        "WHERE stage_id=? AND kind='page' AND visit_id IS NULL",
        (text, stage_id),
    )


def _purpose(c, stage_id, text):
    c.execute("UPDATE stages SET purpose=? WHERE id=?", (text, stage_id))


def _before_qa(c):
    """Engineering as a company made before QA had a stage of its own has it: Fixes 2 holds the page a person OKs, as
    the Review page, and no Owner says done; Merge sends a task back to Fixes 2."""
    c.execute("DELETE FROM requirements WHERE stage_id='engineering-fixes-2' AND kind='owner_done'")
    c.execute("UPDATE requirements SET position=0 WHERE stage_id='engineering-fixes-2'")
    c.execute(
        "UPDATE requirements SET stage_id='engineering-fixes-2', line='Review page', position=1 "
        "WHERE stage_id='engineering-qa' AND kind='page'"
    )
    c.execute("DELETE FROM requirements WHERE stage_id='engineering-qa'")
    c.execute("DELETE FROM stages WHERE id='engineering-qa'")
    c.execute(
        "UPDATE stages SET position=position-1 WHERE pipeline_id='engineering' AND position > "
        "(SELECT position FROM stages WHERE id='engineering-fixes-2')"
    )
    _rubric(c, "engineering-fixes-2", EARLIER["engineering-qa/page/rubric"][-1])
    _purpose(c, "engineering-fixes-2", EARLIER["engineering-fixes-2/purpose"][-1])
    _purpose(c, "engineering-merge", MERGE_PURPOSE_RC3)


def _as_rc3(c):
    """Engineering as an rc.3 company has it: Fixes 2 holds the page a person OKs, and its Review pages' and Fixes 2's
    check lines and Fixes 2's purpose read as they shipped then."""
    _before_qa(c)
    _rubric(c, "engineering-review-1", REVIEW_RC3)
    _rubric(c, "engineering-review-2", "  " + REVIEW_RC3.replace(" ", "\n", 3) + " ")  # whitespace is not an edit
    _rubric(c, "engineering-fixes-2", FIXES_2_RUBRIC_RC3)
    _purpose(c, "engineering-fixes-2", FIXES_2_PURPOSE_RC3)


def _no_ids(record):
    """A record without its requirements' ids: QA's are made anew when it is added."""
    out = copy.deepcopy(record)
    for stage in out["stages"]:
        for req in stage["requirements"]:
            req["id"] = None
    return out


def _stage(record, stage_id):
    return next(s for s in record["stages"] if s["id"] == stage_id)


def _page(record, stage_id):
    return next(r for r in _stage(record, stage_id)["requirements"] if r["kind"] == "page")


def _follows(c):
    return [
        json.loads(r[0])
        for r in c.execute(
            "SELECT detail FROM events WHERE action='pipeline.save' AND actor=? ORDER BY rowid", (TICO_ACTOR,)
        )
        if "newer_preset_text" in json.loads(r[0])
    ]


def test_an_rc3_company_gets_qa_and_the_newer_check_lines_and_purposes_and_nothing_else_changes(c):
    now = PS.read(c, "engineering")
    _as_rc3(c)
    before = PS.read(c, "engineering")
    for stage in ("engineering-review-1", "engineering-review-2"):
        _page(now, stage)["settings"] = _page(before, stage)["settings"]
    _upgrade(c)
    new = PS.read(c, "engineering")
    # The QA upgrade still runs. Both single-review stages keep their own rubric.
    assert _no_ids(new) == _no_ids(now)
    assert new["settings_version"] == 1 and PS._untouched(c, "engineering")
    (logged,) = _follows(c)
    assert sorted(logged["newer_preset_text"]) == [
        "engineering-merge/purpose",
        "engineering-qa/page/line",
        "engineering-qa/page/rubric",
    ]
    _upgrade(c)  # a second start changes nothing
    assert PS.read(c, "engineering") == new and len(_follows(c)) == 1


def test_an_edited_line_stays_and_a_changed_pipeline_moves_up_one_version(c):
    record = PS.read(c, "engineering")
    _page(record, "engineering-review-1")["settings"]["rubric"] = "Our own check: " + REVIEW_RC3
    _stage(record, "engineering-fixes-2")["purpose"] = FIXES_2_PURPOSE_RC3 + " Ask Ben first."
    PS.save(c, ANA, record)
    _purpose(c, "engineering-merge", MERGE_PURPOSE_RC3)
    version = PS.read(c, "engineering")["settings_version"]
    assert version > 1
    _upgrade(c)
    new = PS.read(c, "engineering")
    assert _page(new, "engineering-review-1")["settings"]["rubric"] == "Our own check: " + REVIEW_RC3
    assert _stage(new, "engineering-fixes-2")["purpose"] == FIXES_2_PURPOSE_RC3 + " Ask Ben first."
    assert _stage(new, "engineering-merge")["purpose"] != MERGE_PURPOSE_RC3
    assert new["settings_version"] == version + 1
    _upgrade(c)
    assert PS.read(c, "engineering")["settings_version"] == version + 1 and len(_follows(c)) == 1


def test_the_qa_upgrade_does_not_recreate_a_removed_review_stage(c):
    record = PS.read(c, "engineering")
    record["stages"] = [s for s in record["stages"] if s["id"] != "engineering-review-2"]
    PS.save(c, ANA, record)
    _as_rc3(c)
    stages = c.execute(
        "SELECT id, retired_at IS NULL FROM stages WHERE pipeline_id='engineering' ORDER BY id"
    ).fetchall()
    _upgrade(c)
    new = PS.read(c, "engineering")
    assert [
        tuple(r)
        for r in c.execute("SELECT id, retired_at IS NULL FROM stages WHERE pipeline_id='engineering' ORDER BY id")
    ] == sorted([*(tuple(r) for r in stages), ("engineering-qa", 1)])
    assert "engineering-review-2" not in [s["id"] for s in new["stages"]]
    assert _page(new, "engineering-review-1")["settings"]["rubric"] == REVIEW_RC3
    assert _page(new, "engineering-qa")["settings"]["rubric"] == PS.QA_RUBRIC
    assert _stage(new, "engineering-fixes-2")["purpose"] == FIXES_2_PURPOSE_RC3


def test_merge_keeps_sending_a_task_back_to_fixes_2_where_the_company_removed_qa(c):
    """A company that removed QA: its unedited Merge line still names Fixes 2, and moving it to the line that names QA
    would send a task back to a stage it does not have."""
    record = PS.read(c, "engineering")
    record["stages"] = [s for s in record["stages"] if s["id"] != PS.QA_STAGE]
    PS.save(c, ANA, record)
    _purpose(c, "engineering-merge", MERGE_PURPOSE_RC3)
    before = PS.read(c, "engineering")
    _upgrade(c)
    assert PS.read(c, "engineering") == before
    assert _stage(before, "engineering-merge")["purpose"] == MERGE_PURPOSE_RC3
    assert _follows(c) == []


def test_a_stage_whose_requirements_changed_keeps_its_purpose_and_a_retired_pipeline_is_left_alone(c):
    record = PS.read(c, "engineering")
    _stage(record, "engineering-fixes-2")["requirements"].append(PS.github("pr_open"))
    PS.save(c, ANA, record)
    _as_rc3(c)
    _upgrade(c)
    new = PS.read(c, "engineering")
    assert _stage(new, "engineering-fixes-2")["purpose"] == FIXES_2_PURPOSE_RC3
    assert _page(new, "engineering-qa")["settings"]["rubric"] == PS.QA_RUBRIC
    _as_rc3(c)
    c.execute("UPDATE pipelines SET retired_at='2026-11-11T00:00:00Z' WHERE id='engineering'")
    before = PS.read(c, "engineering")
    _upgrade(c)
    assert PS.read(c, "engineering") == before


@pytest.fixture
def one_review(company):
    """A company set up with today's presets: Engineering's one Review stage asks its page the combined rubric."""
    with company.transaction() as conn:
        _team(conn)
        _answers(conn, software="yes")
        PS.ensure_presets(conn)
        yield conn


def test_an_unedited_combined_review_rubric_follows_to_the_one_that_places_a_pr_description_finding(one_review):
    """A finding on the PR description cites the guideline line it breaks as its file:line. A Review page
    still on the rubric before that moves to it; an edited one stays."""
    c = one_review
    before = WORDING.REVIEW_RUBRIC_BEFORE_DESCRIPTION
    assert "PR description" in PS.REVIEW_RUBRIC and before != PS.REVIEW_RUBRIC
    _rubric(c, "engineering-review-1", before)
    _upgrade(c)
    assert _page(PS.read(c, "engineering"), "engineering-review-1")["settings"]["rubric"] == PS.REVIEW_RUBRIC
    assert "engineering-review-1/page/rubric" in _follows(c)[-1]["newer_preset_text"]
    _rubric(c, "engineering-review-1", "Our own check: " + before)
    _upgrade(c)
    assert _page(PS.read(c, "engineering"), "engineering-review-1")["settings"]["rubric"] == "Our own check: " + before


def test_an_unedited_combined_review_rubric_follows_to_the_one_a_page_with_no_blocking_findings_meets(one_review):
    """A page with no blocking findings meets the check when each review names the commit and says what it read. A
    Review page on either earlier combined rubric moves to it; an edited one stays."""
    c = one_review
    assert "no blocking findings" in WORDING.REVIEW_RUBRIC_BEFORE_BUILDER
    for before in (WORDING.REVIEW_RUBRIC_BEFORE_NO_BLOCKERS, WORDING.REVIEW_RUBRIC_BEFORE_DESCRIPTION):
        assert before != PS.REVIEW_RUBRIC
        _rubric(c, "engineering-review-1", before)
        _upgrade(c)
        assert _page(PS.read(c, "engineering"), "engineering-review-1")["settings"]["rubric"] == PS.REVIEW_RUBRIC
    own = "Our own check: " + WORDING.REVIEW_RUBRIC_BEFORE_NO_BLOCKERS
    _rubric(c, "engineering-review-1", own)
    _upgrade(c)
    assert _page(PS.read(c, "engineering"), "engineering-review-1")["settings"]["rubric"] == own


def test_an_unedited_review_rubric_follows_to_the_one_with_the_builder_rule(one_review):
    """Task #3970: Tico's Review bar names the model that built the change and asks for a second review by a different
    maker. A Review page still on Tico's text before it moves to it, so its bar says what the check asks; an edited one
    stays."""
    c = one_review
    before = WORDING.REVIEW_RUBRIC_BEFORE_BUILDER
    _rubric(c, "engineering-review-1", before)
    _upgrade(c)
    assert _page(PS.read(c, "engineering"), "engineering-review-1")["settings"]["rubric"] == PS.REVIEW_RUBRIC
    assert "model that built the change" in PS.REVIEW_RUBRIC
    own = "Our own check: " + before
    _rubric(c, "engineering-review-1", own)
    _upgrade(c)
    assert _page(PS.read(c, "engineering"), "engineering-review-1")["settings"]["rubric"] == own


def test_an_unedited_review_purpose_follows_to_the_one_that_asks_for_a_different_maker_than_the_builders(one_review):
    """Review of #5395: a Review stage that follows to the builder rule is also told to pick the second review's model by
    a different maker than the builder's and to name the builder, so a page that obeys its purpose meets its bar. An
    edited purpose stays."""
    c = one_review
    before = WORDING.REVIEW_PURPOSE_BEFORE_BUILDER
    _purpose(c, "engineering-review-1", before)
    _upgrade(c)
    now = _stage(PS.read(c, "engineering"), "engineering-review-1")["purpose"]
    assert now != before and "different maker" in now and "builder's model" in now, now
    _purpose(c, "engineering-review-1", "Our own: " + before)
    _upgrade(c)
    assert _stage(PS.read(c, "engineering"), "engineering-review-1")["purpose"] == "Our own: " + before


def _saves(c):
    return c.execute("SELECT COUNT(*) FROM events WHERE action='pipeline.save' AND actor=?", (TICO_ACTOR,)).fetchone()[
        0
    ]


def test_a_start_leaves_old_wording_and_an_engineering_without_qa_as_they_are(c):
    """A start's upkeep (`ensure_presets`, every database open) matches no earlier text and adds no stage: only the
    migration moves a company's unedited lines and adds QA, once."""
    _as_rc3(c)
    before, saves = PS.read(c, "engineering"), _saves(c)
    PS.ensure_presets(c)
    PS.ensure_presets(c)
    assert PS.read(c, "engineering") == before and _saves(c) == saves
    assert PS.QA_STAGE not in [s["id"] for s in before["stages"]]
    assert _page(before, "engineering-review-1")["settings"]["rubric"] == REVIEW_RC3


def test_the_migration_changes_nothing_where_every_line_is_current(one_review):
    """A new company, or one the migration already moved: nothing follows and nothing is logged."""
    c = one_review
    ids = [r[0] for r in c.execute("SELECT id FROM pipelines ORDER BY id")]
    before, saves = {pid: PS.read(c, pid) for pid in ids}, _saves(c)
    WORDING.up(c)
    assert {pid: PS.read(c, pid) for pid in ids} == before and _saves(c) == saves


def test_unedited_growth_experiments_lines_follow_and_an_edited_one_stays(one_review):
    """The lines pipeline_presets_more's presets shipped with before follow as the pair's do."""
    c = one_review
    now = _texts("growth-experiments")
    _purpose(c, "growth-experiments-ideas", WORDING.IDEAS_RC3)
    _rubric(c, "growth-experiments-building", WORDING.GO_LIVE_RC6)
    _purpose(c, "growth-experiments-running", "Our own: " + WORDING.RUNNING_RC3)
    WORDING.up(c)
    record = PS.read(c, "growth-experiments")
    assert _stage(record, "growth-experiments-ideas")["purpose"] == now["growth-experiments-ideas/purpose"]
    assert (
        _page(record, "growth-experiments-building")["settings"]["rubric"]
        == (now["growth-experiments-building/page/rubric"])
    )
    assert _stage(record, "growth-experiments-running")["purpose"] == "Our own: " + WORDING.RUNNING_RC3
    assert sorted(_follows(c)[-1]["newer_preset_text"]) == [
        "growth-experiments-building/page/rubric",
        "growth-experiments-ideas/purpose",
    ]


def test_the_migration_runner_on_a_plain_connection_adds_qa_and_moves_the_wording(company):
    """The runner hands a migration the connection it opened, which reads rows as tuples: the runtime readers this
    migration calls read them by name all the same."""
    with company.transaction() as c:
        _team(c)
        _answers(c, software="yes")
        legacy_pair(c)
        PS.ensure_presets(c)
        _as_rc3(c)
    _apply(company)
    with company.transaction() as c:
        new = PS.read(c, "engineering")
        assert PS.QA_STAGE in [s["id"] for s in new["stages"]]
        assert _page(new, PS.QA_STAGE)["settings"]["rubric"] == PS.QA_RUBRIC
        assert _stage(new, "engineering-fixes-2")["purpose"] == WORDING.FIXES_2_PURPOSE


def test_a_company_that_says_it_builds_no_software_at_the_upgrade_gets_qa_back_with_its_pair(company):
    """A company that said no to software has its untouched pair retired at version 1 (`_retire_software`). The
    migration catches them up where they are, still retired, so a later yes brings Engineering back with QA and Fixes
    2's current purpose. A pipeline a person changed and retired is left as it was."""
    with company.transaction() as c:
        _team(c)
        _answers(c, software="yes")
        legacy_pair(c)
        PS.ensure_presets(c)
        _before_qa(c)
        _answers(c, software="no")
        PS.ensure_presets(c)
        retired = c.execute("SELECT retired_at, settings_version FROM pipelines WHERE id='engineering'").fetchone()
        assert retired[0] and retired[1] == 1
    _apply(company)
    with company.transaction() as c:
        assert tuple(
            c.execute("SELECT retired_at, settings_version FROM pipelines WHERE id='engineering'").fetchone()
        ) == tuple(retired)
        _answers(c, software="yes")
        PS.ensure_presets(c)
        back = PS.read(c, "engineering")
        assert not c.execute("SELECT retired_at FROM pipelines WHERE id='engineering'").fetchone()[0]
        assert PS.QA_STAGE in [s["id"] for s in back["stages"]]
        assert _stage(back, "engineering-fixes-2")["purpose"] == WORDING.FIXES_2_PURPOSE
        assert _page(back, PS.QA_STAGE)["settings"]["rubric"] == PS.QA_RUBRIC


def test_a_person_retired_pipeline_is_left_as_it_was(c):
    _before_qa(c)
    PS.retire(c, ANA, "product")
    PS.retire(c, ANA, "engineering")
    before = PS.read(c, "engineering")
    _upgrade(c)
    assert PS.read(c, "engineering") == before


def test_the_migration_reads_none_of_the_presets_a_later_release_ships(c, monkeypatch):
    """What the migration compares with and writes is frozen in it: a later preset without QA, or with another QA check
    line, changes nothing it does."""
    _as_rc3(c)
    later = copy.deepcopy(PS.PRESETS["engineering"])
    later["stages"] = [s for s in later["stages"] if s["id"] != PS.QA_STAGE]
    monkeypatch.setitem(PS.PRESETS, "engineering", later)
    WORDING.up(c)
    new = PS.read(c, "engineering")
    assert PS.QA_STAGE in [s["id"] for s in new["stages"]]
    assert _page(new, PS.QA_STAGE)["settings"]["rubric"] == WORDING.TARGETS["engineering"]["engineering-qa/page/rubric"]
    assert (_page(new, PS.QA_STAGE)["line"], _stage(new, "engineering-merge")["purpose"]) == (
        "QA report",
        WORDING.MERGE_PURPOSE,
    )


def test_the_migration_tightens_no_sign_off_a_later_preset_makes_people_only(one_review, monkeypatch):
    """Which OKs are people only is the start's to restore from the presets it ships (`_fill`), never the migration's:
    a replay reads none of a later release's presets, so its result is the same whatever they say."""
    c = one_review
    later = copy.deepcopy(PS.PRESETS["engineering"])
    _page(later, PS.QA_STAGE)["who_oks"] = "people_only"
    monkeypatch.setitem(PS.PRESETS, "engineering", later)
    WORDING.up(c)
    assert _page(PS.read(c, "engineering"), PS.QA_STAGE)["who_oks"] == "none"


def test_run_newest_first_on_a_company_at_the_floor_it_adds_qa(tmp_path):
    """On a company at the compatibility floor, pending files may run in any order: run first, this migration has the
    columns Pipeline Settings reads (`stages.side`, `requirements.person_ids`) made first (CUTOVER_PREREQUISITES)."""
    at = "2026-11-18T06:38:28.430885Z"
    with closing(at_floor(tmp_path / "floor.sqlite")) as conn:
        conn.execute(
            "INSERT INTO pipelines (id,name,goal,prefix,preset,settings_version,created_at,updated_at) "
            "VALUES ('engineering','Engineering','From a task to a published release.','E','engineering',1,?,?)",
            (at, at),
        )
        for i, (sid, kind, name) in enumerate(
            [
                ("engineering-review-2", "work", "Review 2"),
                ("engineering-fixes-2", "work", "Fixes 2"),
                ("engineering-done", "done", "Done"),
                ("engineering-closed", "closed", "Closed"),
            ]
        ):
            conn.execute(
                "INSERT INTO stages (id,pipeline_id,position,kind,name,created_at,updated_at) VALUES (?,?,?,?,?,?,?)",
                (sid, "engineering", i, kind, name, at, at),
            )
        conn.execute(
            "INSERT INTO requirements (id,stage_id,kind,source,condition,created_at,position) "
            "VALUES ('checks','engineering-fixes-2','item','github','checks_pass',?,0)",
            (at,),
        )
        conn.execute(
            "INSERT INTO requirements (id,stage_id,kind,settings,who_oks,line,created_at,position) "
            "VALUES ('page','engineering-fixes-2','page','{\"rubric\": \"Our own check.\"}','people_only','Review page',?,1)",
            (at,),
        )
        mine = next(m for m in migrations.files() if m.version == MIGRATION)
        migrations._run(conn, mine)
        stages = [r[0] for r in conn.execute("SELECT id FROM stages WHERE pipeline_id='engineering' ORDER BY position")]
        assert stages == [
            "engineering-review-2",
            "engineering-fixes-2",
            PS.QA_STAGE,
            "engineering-done",
            "engineering-closed",
        ]
        moved = conn.execute(
            "SELECT who_oks, json_extract(settings, '$.rubric') FROM requirements "
            "WHERE stage_id=? AND kind='page' AND withdrawn_at IS NULL",
            (PS.QA_STAGE,),
        ).fetchall()
        assert [tuple(r) for r in moved] == [("people_only", "Our own check.")]


# ----------------------------------------------------------------------------- QA, added to a company made before it
def test_an_edited_engineering_pipeline_gets_qa_with_the_page_its_person_oks_as_it_was_set(c):
    _before_qa(c)
    record = PS.read(c, "engineering")
    page = _page(record, "engineering-fixes-2")
    page["settings"] = {**page["settings"], "rubric": "Our own check."}
    PS.save(c, ANA, record)
    version = PS.read(c, "engineering")["settings_version"]
    _upgrade(c)
    new = PS.read(c, "engineering")
    names = [s["name"] for s in new["stages"]]
    assert names == ["On deck", "Build", "Review 1", "Fixes 1", "Review 2", "Fixes 2", "QA", "Merge", "Release"]
    fixes, qa = _stage(new, "engineering-fixes-2"), _stage(new, "engineering-qa")
    assert [r["condition"] or r["kind"] for r in fixes["requirements"]] == ["owner_done", "checks_pass"]
    assert [r["condition"] or r["kind"] for r in qa["requirements"]] == ["checks_pass", "page"]
    assert qa["owner"] == fixes["owner"] == "bot:builder"
    moved = _page(new, "engineering-qa")
    assert (moved["person_id"], moved["who_oks"], moved["settings"]["rubric"]) == (
        ANA,
        "people_only",
        "Our own check.",
    )
    assert (moved["line"], moved["settings"].get("document")) == ("QA report", "QA report")  # the preset's line
    assert new["settings_version"] == version + 2  # QA added, then the page's line moved to the preset's
    # Once: a second start changes nothing, and a QA stage a person removes stays removed.
    _upgrade(c)
    assert PS.read(c, "engineering")["settings_version"] == version + 2
    new["stages"] = [s for s in new["stages"] if s["id"] != "engineering-qa"]
    PS.save(c, ANA, new)
    _upgrade(c)
    assert "QA" not in [s["name"] for s in PS.read(c, "engineering")["stages"]]


def test_a_task_waiting_in_fixes_2_on_the_old_page_moves_on_to_qa_once_the_builder_says_done(c):
    """A task in Fixes 2 when QA is added, its page attached and waiting on the person: the page leaves Fixes 2 with
    the requirement, so the task waits on the Builder's done (the never-stuck check wakes it) and then moves to QA,
    where the Builder writes the QA report and the person is asked. Nothing is left waiting on a requirement gone."""
    _before_qa(c)
    c.execute("UPDATE requirements SET withdrawn_at=? WHERE kind='item' AND stage_id LIKE 'engineering-%'", (H.now(),))
    row = H.task_create(c, ANA, "Saved carts", "Let a shopper keep a cart.", ANA, pipeline="engineering", lint=False)
    row = E.move(c, row["id"], "engineering-fixes-2", ANA, "Waiting on the person's OK")
    old = c.execute("SELECT id FROM requirements WHERE stage_id='engineering-fixes-2' AND kind='page'").fetchone()[0]
    c.execute(
        "INSERT INTO requirement_pages (id, visit_id, requirement_id, file_id, version, item_versions, attached_by_id, "
        "created_at) VALUES (?,?,?,?,?,?,?,?)",
        (H.new_id(), row["visit"]["id"], old, "f-page", 1, "{}", row["owner_id"], H.now()),
    )
    _upgrade(c)
    c.execute("UPDATE requirements SET withdrawn_at=? WHERE stage_id='engineering-qa' AND kind='item'", (H.now(),))
    row = E.task(c, row["id"])
    assert row["stage_id"] == "engineering-fixes-2"
    (done,) = R.standings(c, row)
    assert (done.requirement["kind"], done.state, done.on) == ("owner_done", R.NOT_MET, "bot:builder")
    A.answer(c, row["id"], done.requirement["id"], "bot:builder", "done", "Fixed", seen_version=row["version"])
    qa = E.task(c, row["id"])
    assert qa["stage_id"] == "engineering-qa"
    (page,) = R.standings(c, qa)
    assert (R.name_of(page.requirement), page.state, page.on) == ("QA report", R.NOT_MET, "bot:builder")
    assert N.rules_hold(c) == []


def test_a_task_past_fixes_2_when_qa_is_added_keeps_the_persons_ok_for_its_release(c):
    """A task a person OK'd in Fixes 2 and in Release when QA is added never visits QA: its OK on the page that moved
    still lets the Release Owner cut its release. A task with no such OK is still refused, named for QA."""
    from backend.item_sources import github_release as GR

    _before_qa(c)
    # Merge's PR merged can't be pushed past: taken off, so the tasks can be moved to Release.
    c.execute("UPDATE requirements SET withdrawn_at=? WHERE kind='item' AND stage_id LIKE 'engineering-%'", (H.now(),))
    page = c.execute("SELECT id FROM requirements WHERE stage_id='engineering-fixes-2' AND kind='page'").fetchone()[0]
    row = H.task_create(c, ANA, "Saved carts", "Let a shopper keep a cart.", ANA, pipeline="engineering", lint=False)
    row = E.move(c, row["id"], "engineering-fixes-2", ANA, "Reviewed")
    c.execute(
        "INSERT INTO answers (id, visit_id, requirement_id, by_id, answer, notes, created_at) VALUES (?,?,?,?,?,?,?)",
        (H.new_id(), row["visit"]["id"], page, ANA, "ok", "Ship it", H.now()),
    )
    oked = E.move(c, row["id"], "engineering-release", ANA, "Merged")["id"]
    # Moved over Fixes 2 from On deck: never signed off anywhere.
    row = H.task_create(c, ANA, "Guest checkout", "Let a guest pay.", ANA, pipeline="engineering", lint=False)
    never = E.move(c, row["id"], "engineering-release", ANA, "Merged")["id"]
    tasks = [oked, never]
    assert [GR.unsigned(c, E.task(c, t)) for t in tasks] == [None, "Fixes 2"]
    _upgrade(c)
    assert [GR.unsigned(c, E.task(c, t)) for t in tasks] == [None, "QA"]


def test_experiments_freeform_page_approval_migration_drops_release_report_and_keeps_edits(c):
    """Unedited Growth/Success Experiments Building gates drop hardcoded 'Release report'; user-edited stages stay."""
    mig = importlib.import_module("backend.migrations.20261208204500_experiments_freeform_page_approval")
    c.execute("UPDATE stages SET purpose=? WHERE id='growth-experiments-building'", (mig.OLD_BUILDING_PURPOSE,))
    c.execute("UPDATE stages SET purpose=? WHERE id='growth-experiments-running'", (mig.OLD_GROWTH_RUNNING_PURPOSE,))
    c.execute(
        "UPDATE requirements SET line='Release report', settings=json_set(settings, '$.document', 'Release report') "
        "WHERE stage_id='growth-experiments-building' AND kind='page' AND visit_id IS NULL"
    )
    c.execute("UPDATE stages SET purpose='Our custom success gate.' WHERE id='success-experiments-building'")
    mig.up(c)
    mig.up(c)  # idempotent
    building = PS.read(c, "growth-experiments")["stages"][1]
    assert building["purpose"] == mig.NEW_BUILDING_PURPOSE
    assert building["requirements"][0]["line"] == "Go-live"
    assert "document" not in building["requirements"][0]["settings"]
    assert PS.read(c, "growth-experiments")["stages"][2]["purpose"] == mig.NEW_GROWTH_RUNNING_PURPOSE
    assert PS.read(c, "success-experiments")["stages"][1]["purpose"] == "Our custom success gate."


def test_every_changed_preset_line_keeps_its_old_text_and_the_record_is_current():
    """A preset line whose shipped text changed has that text in a migration's PRESET_EARLIER, or a company still on it
    would keep it; and the
    record holds every line the presets ship now (`--write` after a change)."""
    shipped, now = json.loads(SHIPPED.read_text()), _now()
    assert _lost(shipped, now) == []
    assert {path: _hash(text) for path, text in now.items()} == shipped, (
        "run python -m backend.tests.test_preset_texts --write"
    )


def _write():
    """Record the texts the presets ship with now, once every changed line's old text is in a PRESET_EARLIER."""
    now = _now()
    if SHIPPED.exists():
        lost = _lost(json.loads(SHIPPED.read_text()), now)
        if lost:
            sys.exit(f"Add the old text of {', '.join(lost)} to a migration's PRESET_EARLIER first.")
    SHIPPED.write_text(json.dumps({path: _hash(text) for path, text in sorted(now.items())}, indent=1) + "\n")


if __name__ == "__main__" and sys.argv[1:] == ["--write"]:
    _write()
