"""One Needs-you build reads each kind of row once for the whole list, not once per item: a page to OK, a bot's ❓ and
a bot that cannot run each add no statement (live, Nov 18: 834 statements a build for the company's person, most of
them one page's reads at a time). The list a snapshot's batched reads give is the one the row-by-row reads give, byte
for byte; and the route serves a list's next pages from the build that gave its first (backend/needs_cache.py).

Synthetic rows only: the fictional company (backend/tests/helpers/engine.py).
"""

import json

import pytest

from backend import item_metadata as IM
from backend import needs_cache, needs_share, read_cache
from backend import question_marks as Q
from backend import task_engine as E
from backend import task_pages as P
from backend import views as V
from backend import waiting_on as W
from backend.blobs import Blobs
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import Identity, headers
from backend.tests.helpers.page_requirement import _page, _say

ANA, BEN = X.ANA, "human:ben"
STAGES = (
    {"name": "Build", "owner": "assignee", "requirements": [{"kind": "owner_done"}]},
    {"name": "Review", "owner": "assignee", "requirements": [{"kind": "ok", "person": ANA, "line": "OK the build"}]},
)
SPEC = (
    {
        "name": "Spec",
        "owner": "assignee",
        "requirements": [{"kind": "page", "line": "Spec page", "person": ANA, "who_oks": "none"}],
    },
)
# A review page for the PR's newest commit, for Ana to OK. Its PR's repository is named in mixed case, as GitHub gives
# it: `item_key` is NOCASE, so its link finds its metadata whatever the case of either.
REVIEW = (
    {
        "name": "Review",
        "owner": "assignee",
        "requirements": [
            {
                "kind": "page",
                "line": "Review page",
                "person": ANA,
                "who_oks": "none",
                "settings": {"at_head": True, "rubric": "Reviewed"},
            }
        ],
    },
)
REVIEW_PRS = (("Acme/Widgets#7", "Acme/Widgets#7"), ("ACME/widgets#8", "acme/Widgets#8"))  # (link's key, saved key)
WHO = {ANA: Identity(ANA, "owner", "ana@acme.example"), BEN: Identity(BEN, "human", "ben@acme.example")}


BOTS = [f"worker{n:02d}" for n in range(20)]


def company(api, pages, questions, idle):
    """OKs and work for twenty bots, then `more` of the rest."""
    store = api.app.state.store
    store.blobs = store.blobs or Blobs(store.settings)
    with store.transaction() as c:
        for slug in [*BOTS, "manager", "writer"]:
            X.bot(c, slug)
        X.bot(c, "idle", computer=False)  # a cloud bot whose machine is being made
        c.execute("INSERT INTO cloud_machines (bot, mode, placement) VALUES ('idle', 'cloud', 'own')")
        X.bot(c, "stuck", computer=False)
        c.execute("UPDATE bot_config SET owner_id='ben' WHERE bot='worker01'")
        X.pipeline(c, "eng", "Engineering", STAGES, manager="bot:manager")
        X.pipeline(c, "product", "Product", SPEC, manager="bot:manager")
        for k in range(40):
            row = X.new_task(c, ANA, f"Company task {k}", "eng", assignee=f"bot:{BOTS[k % len(BOTS)]}")
            if k % 4 == 0:
                person = BEN if k % 8 == 0 else ANA
                shows = X.shown(c, bot=row["owner_id"])
                E.add_requirement(
                    c, row["id"], row["owner_id"], "ok", person, f"OK {k}", seen_version=row["version"], shows=shows
                )
        X.new_task(c, ANA, "Waits for its machine", "eng", assignee="bot:idle")
        X.new_task(c, ANA, "Held up by a bot on no computer", "eng", assignee="bot:stuck")
        X.pipeline(c, "review", "Review", REVIEW, manager="bot:manager")
        for linked, saved in REVIEW_PRS:
            row = X.new_task(c, ANA, f"Review {linked}", "review", assignee="bot:writer")
            repo, number = linked.split("#")
            c.execute(
                "INSERT INTO task_links (id, task_id, kind, url, repo, number, source, item_type, item_key, created_at) "
                "VALUES (?,?,'pr',?,?,?,'github','pr',?,?)",
                (H.new_id(), row["id"], f"https://github.com/{repo}/pull/{number}", repo, int(number), linked, H.now()),
            )
            IM.save(c, "github", "pr", saved, {"state": "open", "head_sha": "aaa", "merged_sha": None}, 1)
            fid, _ = _page(c, store, f"<p>Reviewed {linked} at aaa</p>")
            made = P.attach(c, row["id"], "Review page", "page:" + fid, "bot:writer", seen_version=row["version"])
            _say(c, made, "met")
    more(store, pages, questions, idle)
    return store


def more(store, pages, questions, idle, start=0):
    """`pages` more specs for Ana to OK (the first one ever sent back once and attached again), `questions` more ❓ to
    Ana (half on tasks, half in direct chats) and `idle` more bots on no computer, numbered on from `start`."""
    with store.transaction() as c:
        for n in range(start, start + idle):
            X.bot(c, f"idle{n:02d}", computer=False)
        for k in range(start, start + pages):
            row = X.new_task(c, ANA, f"Spec {k}", "product", assignee="bot:writer")
            fid, _ = _page(c, store, f"<h1>Spec {k}</h1>")
            made = P.attach(c, row["id"], "Spec page", "page:" + fid, "bot:writer", seen_version=row["version"])
            _say(c, made, "met")
            if k == 0:  # sent back once, then a new version attached: the person who sent it back is asked again
                X.answer(c, E.task(c, row["id"]), made["requirement_id"], "no", ANA, "Say what it costs")
                _page(c, store, "<h1>Spec 0</h1><p>It costs 10 dollars.</p>", fid=fid)
                again = P.attach(
                    c, row["id"], "Spec page", "page:" + fid, "bot:writer", seen_version=E.task(c, row["id"])["version"]
                )
                _say(c, again, "met")
        tasks = [r[0] for r in c.execute("SELECT id FROM tasks WHERE title LIKE 'Company task %' ORDER BY rowid")]
        half = questions // 2
        for k, task_id in enumerate(tasks[start : start + half], start):
            owner = E.task(c, task_id)["owner_id"]
            said = H.task_comment(c, owner, task_id, f"Should note {k} go out on Friday?", wake=False)
            Q.mark(c, owner, said["id"], ANA)
        for k in range(start, start + questions - half):
            Q.ask_in_chat(c, f"bot:{BOTS[k]}", ANA, f"Which tone should note {k} take?")


def restrict(store):
    """Every page an audience of its own (Ana's), so each title shown passes a restricted page's audience check."""
    with store.transaction() as c:
        c.execute(
            "INSERT OR IGNORE INTO pages(file_id, audience, created_at, updated_at) "
            "SELECT id, ?, ?, ? FROM bot_files WHERE mime='text/html'",
            (json.dumps({"people": [ANA]}), H.now(), H.now()),
        )


def build(api, person, how, **kw):
    """(the person's Needs you, the statements it took): `how` "snapshot" in one read transaction, as the route
    reads it; "rows" with no snapshot cache (read_cache.cache gives None, as outside a snapshot), where nothing is
    primed or kept between reads and each item reads its own rows."""
    store, seen = api.app.state.store, []
    with pytest.MonkeyPatch.context() as patched:
        # A build of its own each time: what is measured here is the build's reads, not a list kept from the last.
        patched.setattr(needs_share, "mark", lambda c: None)
        if how == "rows":
            patched.setattr(read_cache, "cache", lambda c: None)
        with store.read_transaction() as c:
            c.set_trace_callback(seen.append)
            items = V.needs_shown(c, api.app.state.auth, WHO[person], **kw)  # as served: page titles included
            c.set_trace_callback(None)
    if how == "rows":  # the reference read each PR's metadata on its own, never in a batch
        assert not any("FROM item_metadata" in sql and "json_each" in sql for sql in seen)
    return items, (len(seen) if how == "snapshot" else seen)


@pytest.mark.parametrize("count_only", [False, True])
def test_the_batched_build_is_the_row_by_row_build_byte_for_byte(api, count_only):
    company(api, pages=6, questions=6, idle=4)
    for person in (ANA, BEN):
        batched, _ = build(api, person, "snapshot", count_only=count_only)
        rows, read = build(api, person, "rows", count_only=count_only)
        assert json.dumps(batched, sort_keys=True, default=str) == json.dumps(rows, sort_keys=True, default=str)
        if person == ANA and not count_only:
            assert any("FROM item_metadata WHERE source=" in sql for sql in read)
    if not count_only:
        mine, _ = build(api, ANA, "snapshot")
        kinds = {item["kind"] for item in mine}
        assert {"ask", "question", "paused"} <= kinds, kinds
        assert len([item for item in mine if item["kind"] == "ask" and (item.get("ask") or {}).get("page")]) == 6 + 2
        # The review pages are for their PRs' newest commits: each is Ana's to OK, not stale.
        reviews = [item for item in mine if str((item.get("task") or {}).get("title")).startswith("Review ")]
        assert len(reviews) == len(REVIEW_PRS), [item["line"] for item in mine]


def test_more_pages_questions_and_idle_bots_read_no_more_statements(api):
    """A build's statements do not grow with its items: six times the pages, ❓s and bots that cannot run read the same
    statements, give or take a chunk."""
    store = company(api, pages=3, questions=2, idle=2)
    restrict(store)
    few_items, few = build(api, ANA, "snapshot")
    more(store, pages=15, questions=12, idle=12, start=3)
    restrict(store)
    many_items, many = build(api, ANA, "snapshot")
    titled = [i for i in many_items if (i.get("ask") or {}).get("page") and i.get("about")]
    assert len(titled) >= 18, len(titled)  # each spec's title shown, through its page's audience
    assert len(many_items) >= len(few_items) + 20
    assert many <= few + 3, (few, many)
    # a ❓ in a direct chat waits on its own task: those tasks' stages are one more batch of each, not one per ❓
    assert many <= 154, many


def test_a_private_question_with_no_work_stage_ahead_is_never_read_whole_on_the_ladder(api, monkeypatch):
    """Whether a private task may fall to a person because its next stage shuts someone out (`W._falls`) reads the
    whole task only where a work stage follows its own: a direct-chat ❓ waits on a private task in its pipeline's last
    work stage, where nobody can be shut out. A private task with a stage ahead is still read, and one whose next
    stage's owner cannot read it still falls to its person, so its prompt to share it stays
    (backend/tests/test_stuck_card_share.py)."""
    store = company(api, pages=1, questions=8, idle=0)
    with store.transaction() as c:
        ahead = X.new_task(c, ANA, "Private build", "eng", assignee="bot:worker00")
        X.pipeline(c, "handoff", "Handoff", ({**STAGES[0]}, {"name": "Check", "owner": BEN, "requirements": []}))
        shut = X.new_task(c, ANA, "Private handoff", "handoff", assignee="bot:worker00")
        c.execute("UPDATE tasks SET private=1 WHERE id IN (?, ?)", (ahead["id"], shut["id"]))
    read = []
    real = E.task
    monkeypatch.setattr(E, "task", lambda conn, task_id: read.append(task_id) or real(conn, task_id))
    with store.read_transaction() as c:
        last = {
            str(task_id)
            for task_id, pipeline_id, stage_id in c.execute(
                "SELECT id, pipeline_id, stage_id FROM tasks WHERE private=1 AND status='open' AND id NOT IN (?, ?)",
                (ahead["id"], shut["id"]),
            )
            if [s["id"] for s in E.main_work(E.stages(c, pipeline_id))][-1:] == [stage_id]
        }
        assert len(last) >= 4, last  # each direct-chat ❓'s task
        found = W._ladder_tasks(c, ANA, True, set(), c.execute(W._STAGE_ASKS).fetchall())
    assert not last & set(read), sorted(last & set(read))
    assert {ahead["id"], shut["id"]} <= set(read)
    assert shut["id"] in found and not last & found, found  # Ben owns Check and cannot read it: it falls to Ana


def test_the_next_pages_come_from_the_build_that_gave_the_first(api, monkeypatch):
    """A walk through the pages builds the list once: the cursor names the version its page came from, and a page of
    that version is cut from the same build while it is held. Once a build gives the person a newer version (the live
    `needs` event's mend), or the held one is TTL old, a cursor from before starts again from the top."""
    company(api, pages=3, questions=4, idle=2)
    builds = []
    real = V.needs_items

    def counted(*args, **kw):
        builds.append(kw.get("count_only", False))
        return real(*args, **kw)

    monkeypatch.setattr(V, "needs_items", counted)
    whole = api.get("/api/v2/needs-you", headers=headers("ana-test")).json()
    builds.clear()
    walked, url = [], "/api/v2/needs-you?limit=5"
    while url:
        page = api.get(url, headers=headers("ana-test")).json()
        assert page["version"] == whole["version"] and page["count"] == whole["count"]
        assert page["bots"] and page["by_kind"] == whole["by_kind"] and "snoozed_until" in page
        walked += page["items"]
        url = f"/api/v2/needs-you?limit=5&cursor={page['next']}" if page["next"] else None
    assert walked == whole["items"] and len(walked) > 10
    assert builds == [False]  # the first page built it; every next page was cut from that build
    # Another person never gets Ana's build, not even with her cursor.
    builds.clear()
    ben = api.get("/api/v2/needs-you?limit=5", headers=headers("ben-test")).json()
    theirs = api.get(f"/api/v2/needs-you?limit=5&cursor={whole['version']}.5", headers=headers("ben-test")).json()
    assert builds == [False, False] and theirs["restart"] is True
    assert all(item["id"] not in {i["id"] for i in walked} for item in ben["items"] + theirs["items"])
    # A write: the cursor still names the list its first page came from, and is cut from it...
    first = api.get("/api/v2/needs-you?limit=5", headers=headers("ana-test")).json()
    with api.app.state.store.transaction() as c:
        task_id = c.execute("SELECT id FROM tasks WHERE title='Company task 30'").fetchone()[0]
        said = H.task_comment(c, E.task(c, task_id)["owner_id"], task_id, "Ship it on Monday?", wake=False)
        Q.mark(c, E.task(c, task_id)["owner_id"], said["id"], ANA)
    builds.clear()
    pinned = api.get(f"/api/v2/needs-you?limit=5&cursor={first['next']}", headers=headers("ana-test")).json()
    assert pinned["version"] == first["version"] and "restart" not in pinned and builds == []
    # ...until the live event's mend builds the new version: then it starts again from a new build.
    mend = api.get(f"/api/v2/needs-you?ids={walked[0]['id']}", headers=headers("ana-test")).json()
    assert mend["version"] != first["version"] and mend["count"] == first["count"] + 1
    builds.clear()
    later = api.get(f"/api/v2/needs-you?limit=5&cursor={first['next']}", headers=headers("ana-test")).json()
    assert later["restart"] is True and later["version"] == mend["version"] and builds == [False]
    # A held list serves for TTL seconds from when its snapshot began, no longer.
    now = [needs_cache.clock() + 1.0]
    monkeypatch.setattr(needs_cache, "clock", lambda: now[0])
    fresh = api.get("/api/v2/needs-you?limit=5", headers=headers("ana-test")).json()
    now[0] += needs_cache.TTL + 1
    builds.clear()
    aged = api.get(f"/api/v2/needs-you?limit=5&cursor={fresh['next']}", headers=headers("ana-test")).json()
    assert builds == [False] and aged["version"] == fresh["version"] and "restart" not in aged
    assert aged["items"] == api.get("/api/v2/needs-you", headers=headers("ana-test")).json()["items"][5:10]


def test_the_cache_holds_a_bounded_number_of_lists_and_one_version_a_viewer():
    held = needs_cache.NeedsCache()
    for n in range(needs_cache.MAX_ENTRIES + 10):
        held.keep(f"viewer{n}", "v1", [{"id": n}], None, needs_cache.begin())
    assert len(held) == needs_cache.MAX_ENTRIES and held.get("viewer0", "v1") is None
    held.keep("viewer99", "v1", [], None, needs_cache.begin())
    held.keep("viewer99", "v2", [], None, needs_cache.begin())
    assert held.get("viewer99", "v1") is None and held.get("viewer99", "v2") is not None


def test_a_build_that_began_before_another_never_takes_its_place(monkeypatch):
    """Two builds of a viewer's list run at once. The one whose snapshot began first (before a change) ends last: it
    is not kept over the newer one, whose cursors stay served, and nothing it held ages from when it ended."""
    now = [5000.0]
    monkeypatch.setattr(needs_cache, "clock", lambda: now[0])
    held = needs_cache.NeedsCache()
    older = needs_cache.begin()
    now[0] += 1
    newer = needs_cache.begin()
    now[0] += 4
    held.keep("ana", "after", [{"id": "b"}], None, newer)
    now[0] += 10
    held.keep("ana", "before", [{"id": "a"}], None, older)  # the slow build that began first ends last
    assert held.get("ana", "before") is None
    kept = held.get("ana", "after")
    assert kept is not None and kept.items == [{"id": "b"}]
    # Its newer one evicted for room, the older build is still not kept.
    for n in range(needs_cache.MAX_ENTRIES):
        held.keep(f"viewer{n}", "v1", [], None, needs_cache.begin())
    assert held.get("ana", "after") is None
    held.keep("ana", "before", [{"id": "a"}], None, older)
    assert held.get("ana", "before") is None
    # A list serves until TTL after its snapshot began, not after the build ended; one that old already is not kept.
    now[0] = newer + needs_cache.TTL + 0.5
    held.keep("ana", "after", [{"id": "b"}], None, newer)
    assert held.get("ana", "after") is None
    fresh = needs_cache.begin()
    now[0] += needs_cache.TTL - 1
    held.keep("ana", "later", [{"id": "c"}], None, fresh)
    assert held.get("ana", "later") is not None
    now[0] += 2
    assert held.get("ana", "later") is None


def test_a_page_cut_from_a_held_build_leaves_out_a_task_the_caller_no_longer_reads(api, monkeypatch):
    """Ben loses a task in his list (it is made private) after he read the first page: his next cursor does not give a
    page of the held build, whose counts still hold it. The list is built again without it, starting from the top
    (`restart`), as before the cache. A cursor hit while he still reads every task in it checks them all in one
    statement besides his task rules."""
    company(api, pages=0, questions=0, idle=0)
    store = api.app.state.store
    first = api.get("/api/v2/needs-you?limit=2", headers=headers("ben-test")).json()
    assert first["next"] and first["count"] >= 4, first
    whole = api.get("/api/v2/needs-you", headers=headers("ben-test")).json()
    second = api.get(f"/api/v2/needs-you?limit=2&cursor={first['next']}", headers=headers("ben-test")).json()
    assert "restart" not in second and second["items"] == whole["items"][2:4]
    # A cursor hit reads the caller's task rules and one statement for every task the held list names, never a build.
    seen = []
    take, give = store._take, store._give

    def counting_take():
        c = take()
        c.set_trace_callback(seen.append)
        return c

    def quiet_give(c):
        c.set_trace_callback(None)
        give(c)

    with monkeypatch.context() as patched:
        patched.setattr(store, "_take", counting_take)
        patched.setattr(store, "_give", quiet_give)
        again = api.get(f"/api/v2/needs-you?limit=2&cursor={first['next']}", headers=headers("ben-test")).json()
    assert again == second
    page_reads = [sql for sql in seen if "FROM tasks WHERE id IN" in sql]
    print(f"\n  a cursor hit's statements: {len(seen)}", *seen, sep="\n    ")
    # 14 on the RunsOn run: the request's own five (access clock, caller, people, names) and the check's nine, of
    # which only counsel's copies and the one IN read touch more than a row (BEGIN/COMMIT, clocks, a table probe).
    assert len(page_reads) == 1 and len(seen) <= 14, seen
    gone = whole["items"][-1]["task_id"]  # on his last page, not the one he asks for: only the counts hold it
    assert gone and gone not in {item.get("task_id") for item in second["items"]}
    with store.transaction() as c:
        c.execute("UPDATE tasks SET private=1 WHERE id=?", (gone,))
    later = api.get(f"/api/v2/needs-you?limit=2&cursor={first['next']}", headers=headers("ben-test")).json()
    assert later["restart"] is True and later["version"] != first["version"]
    rebuilt = api.get("/api/v2/needs-you", headers=headers("ben-test")).json()
    assert gone not in {item.get("task_id") for item in rebuilt["items"]}
    assert later["items"] == rebuilt["items"][:2] and later["count"] == first["count"] - 1


def test_a_page_asks_row_is_its_pages_title_while_the_reader_reads_that_version(api):
    """Marketing C3: seven page asks all read "Release report", the document's name. A page ask's row is the submitted
    page's own title (`about` and `line`), only while the reader may read that version: once the page is deleted the
    list's version moves (`version=` is not "unchanged"), a cursor into the held build (backend/needs_cache.py) is
    built again, and every answer shows the ask's own line, never the page's title. A title that is only the file's
    name ("spec.html", this version's or an older one's) names nothing, and the team brief (views.fleet_snapshot) lists the same rows."""
    store = api.app.state.store
    store.blobs = store.blobs or Blobs(store.settings)
    titles = ["Pause 3 rental Google campaigns", "Publish 3 comparison pages", "spec.html", "older"]
    fids = []
    with store.transaction() as c:
        for slug in ("manager", "writer"):
            X.bot(c, slug)
        X.pipeline(c, "product", "Product", SPEC, manager="bot:manager")
        for n, title in enumerate(titles):
            row = X.new_task(c, ANA, f"Release report {n}", "product", assignee="bot:writer")
            fid, _ = _page(c, store, f"<h1>{title}</h1><p>Why, below.</p>")
            if (
                title == "older"
            ):  # named by its first version's file ("spec.html"); the version asked about is "draft-2"
                second, _ = _page(c, store, "<h1>Draft</h1><p>Two.</p>")
                c.execute(
                    "INSERT INTO bot_file_versions (file_id, version, blob_id, digest, size, name, mime, actor, created_at) "
                    "SELECT ?, 2, blob_id, digest, size, 'draft-2.html', mime, actor, created_at FROM bot_file_versions "
                    "WHERE file_id=?",
                    (fid, second),
                )
                c.execute("UPDATE bot_files SET current_version=2 WHERE id=?", (fid,))
                title = "spec.html"
            c.execute("UPDATE bot_files SET title=? WHERE id=?", (title, fid))
            made = P.attach(c, row["id"], "Spec page", "page:" + fid, "bot:writer", seen_version=row["version"])
            _say(c, made, "met")
            fids.append(fid)

    def rows(answer):
        return {i["ask"]["page"]["file_id"]: i for i in answer["items"] if (i.get("ask") or {}).get("page")}

    first = api.get("/api/v2/needs-you?limit=50", headers=headers("ana-test")).json()
    shown = rows(first)
    for fid, title in zip(fids[:2], titles, strict=False):
        assert (shown[fid]["about"], shown[fid]["line"]) == (title, title)
    for fid in fids[2:]:  # a file's name, this version's or an older one's, is no title
        assert shown[fid]["line"] == "Spec page" and "about" not in shown[fid]
    with store.read_transaction() as c:
        brief = V.fleet_snapshot(c, api.app.state.auth, WHO[ANA], lambda row, **k: row)["needs_you"]
    assert rows({"items": brief})[fids[0]]["about"] == titles[0]
    with store.transaction() as c:
        c.execute("UPDATE bot_files SET state='deleted' WHERE id=?", (fids[1],))
    held = api.get(f"/api/v2/needs-you?limit=50&cursor={first['version']}.0", headers=headers("ana-test")).json()
    same = api.get(f"/api/v2/needs-you?version={first['version']}", headers=headers("ana-test")).json()
    assert "unchanged" not in same and same["version"] != first["version"]
    assert held["restart"] is True and held["version"] == same["version"]
    for answer in (same, held):
        shown = rows(answer)
        assert shown[fids[0]]["about"] == titles[0]
        assert shown[fids[1]]["line"] == "Spec page" and "about" not in shown[fids[1]]
        assert "comparison" not in json.dumps(answer)


def test_an_older_versions_ask_shows_the_files_title_only_to_a_reader_of_its_current_version(api, monkeypatch):
    """The title is the file's now, perhaps named for a newer version: an ask about version 1 shows it only to a reader
    who may also read the current version; one refused it (here, its bytes' fence) keeps the ask's own line."""
    from backend import files as F

    store = api.app.state.store
    store.blobs = store.blobs or Blobs(store.settings)
    with store.transaction() as c:
        X.bot(c, "writer")
        fid, _ = _page(c, store, "<h1>Plan</h1>")
        _page(c, store, "<h1>Plan, renamed for the merger</h1>", fid=fid)
        c.execute("UPDATE bot_files SET title='Merger plan' WHERE id=?", (fid,))
    auth, who = api.app.state.auth, WHO[ANA]
    with store.read_transaction() as c:
        assert F.readable_titles(c, auth, who, [(fid, 1), (fid, 2)]) == {
            (fid, 1): "Merger plan",
            (fid, 2): "Merger plan",
        }
    real = F.version_refusal
    monkeypatch.setattr(
        F, "version_refusal", lambda c, a, w, row, n, v: "blob_fence" if n == 2 else real(c, a, w, row, n, v)
    )
    with store.read_transaction() as c:
        assert F.readable_titles(c, auth, who, [(fid, 1), (fid, 2)]) == {}


def preset_company(api, count):
    """The software company's preset pipelines with `count` open tasks over their work stages: a third with an OK of
    Ana's or Ben's, a quarter with a subtask filed on their visit, a fifth with a PR, and each task in a stage that
    approves a document with that document written. Every task's standing reads its stage, its pipeline, the company
    person, its document's live pages, its filed tasks and whether its stage is a Review stage."""
    from contextlib import suppress

    from backend import pipeline_settings as PS
    from backend.store import Problem
    from backend.tests.helpers.product_engineering_presets import _answers, _team
    from backend.tests.helpers.stage_inputs import _link_pr

    store = api.app.state.store
    store.blobs = store.blobs or Blobs(store.settings)
    with store.transaction() as c:
        _team(c)
        _answers(c, software="yes")
        PS.ensure_presets(c)
        X.github_installed(c)
        stages = [
            (str(r[0]), str(r[1]))
            for r in c.execute(
                "SELECT s.id, s.pipeline_id FROM stages s JOIN pipelines p ON p.id=s.pipeline_id "
                "WHERE s.retired_at IS NULL AND p.retired_at IS NULL AND s.kind='work' AND coalesce(s.side,0)=0 "
                "ORDER BY s.pipeline_id, s.position"
            )
        ]
        documents = {
            str(r[0]): str(r[1])
            for r in c.execute(
                "SELECT stage_id, json_extract(settings, '$.document') FROM requirements WHERE stage_id IS NOT NULL "
                "AND kind='page' AND withdrawn_at IS NULL AND json_extract(settings, '$.document') IS NOT NULL"
            )
        }
        written = []
        for k in range(count):
            stage, pipeline = stages[k % len(stages)]
            row = X.new_task(c, ANA, f"Preset task {k}", pipeline, assignee=[ANA, BEN, "bot:pm"][k % 3])
            with suppress(Problem, H.Refused):
                if row["stage_id"] != stage:
                    E.move(c, row["id"], stage, ANA, "Set up for the test")
            if k % 3 == 0:
                with suppress(Problem, H.Refused):
                    X.ok_ask(c, row["id"], ANA, [ANA, BEN][k % 2], f"Ready {k}?")
            if k % 4 == 0:
                with suppress(Problem, H.Refused):
                    X.new_task(c, ANA, f"Filed by {k}", pipeline, assignee=ANA, parent=row["id"])
            if k % 5 == 0:
                _link_pr(c, row["id"], 1000 + k, f"{k + 1:040x}")
            moved = E.task(c, row["id"])
            if moved and moved["stage_id"] in documents:
                written.append((row["id"], documents[moved["stage_id"]]))
    for task_id, document in written:  # best effort: a stage may refuse it, and the standing is read either way
        api.post(
            f"/api/v2/tasks/{task_id}/files",
            json={"document": document, "text": f"<h1>{document}</h1><p>For {task_id}.</p>"},
            headers=headers("ana-test"),
        )
    return store


# A standing's reads of each task that a snapshot reads together for the whole list (waiting_on.prime): its stage and
# pipeline, the company person's address, a document's live pages, the tasks filed on its visit, its Review gate.
def shapes(api, person, monkeypatch, primed=True):
    """{read: how many times it ran} in one snapshot build of the person's Needs you; `primed` False reads each task's
    rows as it comes to it (the snapshot still keeps a row read by id), as before these were read together."""
    from backend import task_requirements as R
    from backend import waiting_on as W

    once = {
        "stage": E.STAGE_SQL,
        "pipeline": E.PIPELINE_SQL,
        "company person": "SELECT id FROM humans WHERE lower(email)=? LIMIT 1",
        "live pages": P.LIVE_DOCUMENTS_SQL,
        "filed": R.FILED_SQL,
        "review gate": R.AT_HEAD_SQL,
    }
    store, seen = api.app.state.store, []
    with monkeypatch.context() as patched:
        if not primed:
            patched.setattr(W, "company_person", W._company_person)
            patched.setattr(E, "prime_parts", lambda *a: None)
            patched.setattr(P, "prime_live_documents", lambda *a: None)
            patched.setattr(R, "_prime_linked_done", lambda *a: None)
        with store.read_transaction() as c:
            c.set_trace_callback(seen.append)
            items = V.needs_items(c, api.app.state.auth, WHO[person])
            c.set_trace_callback(None)
    return {name: sum(1 for s in seen if _same(s, sql)) for name, sql in once.items()}, items


def _same(traced, sql):
    """Whether a traced statement (its values written in) is `sql` (with ? marks)."""
    import re

    value = r"(?:'(?:[^']|'')*'|-?\d+(?:\.\d+)?|NULL)"
    return re.fullmatch(re.escape(" ".join(sql.split())).replace(r"\?", value), " ".join(traced.split())) is not None


def test_a_preset_companys_build_is_the_row_by_row_build_byte_for_byte(api):
    from backend import waiting_on as W

    store = preset_company(api, 40)
    for person in (ANA, BEN):
        for count_only in (False, True):
            batched, _ = build(api, person, "snapshot", count_only=count_only)
            rows, _ = build(api, person, "rows", count_only=count_only)
            assert json.dumps(batched, sort_keys=True, default=str) == json.dumps(rows, sort_keys=True, default=str)
    # Health's plate check: every person's list in one pass.
    with store.read_transaction() as c:
        plates = W.needs_by_person(c)
    with store.read() as c:
        alone = W.needs_by_person(c)
    assert plates, "the company's people have something to act on"
    assert json.dumps(plates, sort_keys=True, default=str) == json.dumps(alone, sort_keys=True, default=str)


def test_a_preset_companys_build_reads_each_tasks_stage_pipeline_pages_and_filed_work_once(api, monkeypatch):
    store = preset_company(api, 40)
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM page_links WHERE target LIKE 'task:%'").fetchone()[0] > 0
    alone, before = shapes(api, ANA, monkeypatch, primed=False)
    # Read as each task comes, each of these runs for several tasks (or stages): the company exercises every one.
    assert all(n >= 2 for n in alone.values()), str(alone)
    together, after = shapes(api, ANA, monkeypatch)
    assert all(n <= 1 for n in together.values()), str((alone, together))
    assert json.dumps(after, sort_keys=True, default=str) == json.dumps(before, sort_keys=True, default=str)


def test_tasks_primed_again_in_a_snapshot_read_nothing_more_until_a_write(api):
    """Needs you primes its whole list, then its briefs and the reader's views prime parts of it again
    (waiting_on.prime): those read no statement, and give the same tasks. The ❓ chats, read already, are not read again
    (question_marks.chat_rows), and an @ list is read once a snapshot (open_mentions.rows). A write in the same
    transaction drops what was read, so the next prime reads again."""
    from backend import open_mentions, waiting_on

    store = company(api, pages=3, questions=4, idle=2)
    with store.read_transaction() as c:
        seen: list[str] = []
        c.set_trace_callback(seen.append)  # first: setting it empties the snapshot's read cache
        ids = [str(r[0]) for r in c.execute("SELECT id FROM tasks WHERE status='open' ORDER BY id")]
        first = waiting_on.prime(c, ids)
        marks = [m["conversation_id"] for m in (H.message(c, q["message_id"]) for q in Q.open_rows(c))]
        mine = open_mentions.rows(c, ANA)
        read = len(seen)
        again = waiting_on.prime(c, ids[: len(ids) // 2])
        chats = Q.chat_rows(c, marks)
        mentions = open_mentions.rows(c, ANA)
        c.set_trace_callback(None)
        assert seen[read:] == [], seen[read:]
        assert again == {i: first[i] for i in ids[: len(ids) // 2]}
        assert chats and all(row["id"] == cid for cid, row in chats.items())
        assert mentions == mine and mentions is not mine
    with store.transaction() as c:
        seen = []
        c.set_trace_callback(seen.append)
        waiting_on.prime(c, ids)
        X.new_task(c, ANA, "One more", "eng", assignee=f"bot:{BOTS[0]}")
        read = len(seen)
        waiting_on.prime(c, ids)
        c.set_trace_callback(None)
        # The per-task primes run again too, not only the task rows: the write dropped the set of tasks primed.
        assert any("FROM task_relations" in s for s in seen[read:]), seen[read:]


def held_and_asked(api, capped, asked, start=0):
    """Ana's rows without a task, numbered on from `start`: `capped` more bots of hers with a cap of their own (daily,
    weekly or monthly) each with an open task, under it; `asked` more decisions the Goals page filed for her (a
    proposal on a task of hers, filed with a ❓ on it); `asked` more Confirm
    cards of hers, each with its message in her Tico chat, and as many that only answer an OK asked of her on a task
    (named by its id or its number), which her list holds already. The first call also adds the one bot over its own
    cap."""
    from backend import usage_limits

    store = api.app.state.store
    room = api.get("/api/v2/assistant", headers=headers("ana-test")).json()["room_id"]
    with store.transaction() as c:
        slugs = [f"capped{n:02d}" for n in range(start, start + capped)] + (["spender"] if start == 0 else [])
        for n, slug in enumerate(slugs, start):
            X.bot(c, slug)
            period = "daily_usd" if slug == "spender" else ("daily_usd", "weekly_usd", "monthly_usd")[n % 3]
            usage_limits.save_own(c, slug, {period: 1}, ANA)
            X.new_task(c, ANA, f"Work for {slug}", "eng", assignee=f"bot:{slug}")
        if start == 0:  # $2 today against its $1 a day
            c.execute(
                "INSERT INTO usage_facts (source, run_id, bot_id, cost_nano, started_at, metered_at, created_at) "
                "VALUES ('estimate', ?, 'spender', ?, ?, ?, ?)",
                (H.new_id(), 2 * 10**9, H.now(), H.now(), H.now()),
            )
            c.execute(
                "INSERT INTO goals (id, title, owner_id, created_at, created_by_id, updated_at) VALUES "
                "('goal-ana', 'Grow', ?, ?, ?, ?)",
                (ANA, H.now(), ANA, H.now()),
            )
        for k in range(start, start + asked):
            row = X.new_task(c, ANA, f"Decide proposal {k}", "eng", assignee=f"bot:{BOTS[k % len(BOTS)]}")
            said = H.task_comment(c, row["owner_id"], row["id"], f"Take proposal {k}?", wake=False)
            Q.mark(c, row["owner_id"], said["id"], ANA)
            c.execute(
                "INSERT INTO goal_proposals (id, kind, goal_id, proposed_by, proposed_at) "
                "VALUES (?, 'kpi_target', 'goal-ana', 'bot:strategy', ?)",
                (f"prop{k:02d}", H.now()),
            )
            c.execute(
                "INSERT INTO goal_asks (kind, ref, owner, task_id, created_at) VALUES ('proposal', ?, ?, ?, ?)",
                (f"prop{k:02d}", ANA, row["id"], H.now()),
            )
            ok = X.new_task(c, ANA, f"OK change {k}", "eng", assignee=f"bot:{BOTS[k % len(BOTS)]}")
            shows = X.shown(c, bot=ok["owner_id"])
            E.add_requirement(
                c, ok["id"], ok["owner_id"], "ok", ANA, f"OK change {k}?", seen_version=ok["version"], shows=shows
            )
            [requirement] = c.execute(
                "SELECT r.id FROM requirements r JOIN visits v ON v.id = r.visit_id WHERE v.task_id=? AND r.kind='ok'",
                (ok["id"],),
            ).fetchall()
            c.execute("UPDATE tasks SET number=? WHERE id=?", (9000 + k, ok["id"]))
            named = ok["id"] if k % 2 else str(9000 + k)
            c.execute(
                "INSERT INTO assistant_actions(id,owner,conversation_id,summary,method,path,body,status,created_at,"
                "proposer) VALUES(?,?,?,?,'POST',?,'{}','pending',?,'assistant')",
                (
                    f"settles{k:02d}",
                    ANA,
                    room,
                    f"OK change {k}",
                    f"/api/v2/tasks/{named}/asks/{requirement[0]}/ok",
                    H.now(),
                ),
            )
            aid = H.new_id()
            c.execute(
                "INSERT INTO assistant_actions(id,owner,conversation_id,summary,method,path,body,status,created_at,"
                "proposer) VALUES(?,?,?,?,'POST','/api/v2/tasks','{}','pending',?,'assistant')",
                (aid, ANA, room, f"Make change {k}", H.now()),
            )
            H._write_message(
                c,
                "bot:assistant",
                ANA,
                f"Needs your OK: change {k}",
                H.conversation(c, room),
                "say",
                {"assistant": True, "action": aid},
                None,
                None,
            )


def test_more_capped_bots_goal_decisions_and_confirm_cards_read_no_more_statements(api):
    """The rows without a task (S6) cost the same whatever their number: Ana's bots with caps of their own read their
    spend in one statement scoped to those bots, and only the one over its cap has its tasks read; her goal decisions'
    ❓, and her Confirm cards' messages, are each one read for all of them. The list is the row-by-row
    build's, and the notice is what usage_limits.over says of the bot held."""
    from backend import usage_limits

    store = company(api, pages=0, questions=0, idle=0)
    held_and_asked(api, capped=2, asked=2)
    few_items, few = build(api, ANA, "snapshot")
    held_and_asked(api, capped=12, asked=10, start=2)
    many_items, many = build(api, ANA, "snapshot")
    kinds = [i["kind"] for i in many_items]
    assert kinds.count("notice") == 1 and kinds.count("tico_ok") == 12, kinds
    assert kinds.count("goal") == 12, kinds  # a proposal each
    [notice] = [i for i in many_items if i["kind"] == "notice"]
    with store.read() as c:
        met = usage_limits.over(c, "spender")
    assert notice["notice"] == {
        "cause": "usage_limit",
        "bot": "spender",
        **{k: met[k] for k in ("period", "spent", "limit", "until")},
    }
    assert met["cap_source"] == "bot" and notice["until"] == met["until"]
    assert all(i["goal"]["mark_id"] for i in many_items if i["kind"] == "goal" and i["goal"]["kind"] == "proposal")
    assert all(i.get("message_id") for i in many_items if i["kind"] == "tico_ok")
    # A card that only answers an OK her list holds is that OK, listed once.
    assert not [i for i in many_items if i["id"].startswith("tico_ok:settles")]
    assert len([i for i in many_items if i["kind"] == "ask" and i["line"].startswith("OK change")]) == 12
    rows, _ = build(api, ANA, "rows")
    assert json.dumps(many_items, sort_keys=True, default=str) == json.dumps(rows, sort_keys=True, default=str)
    print(f"\n  S6 build statements: {few} with 3 capped bots, 2 decisions, 2+2 cards; {many} with 15, 12, 12+12")
    assert many <= few + 3, (few, many)


@pytest.mark.usefixtures("inside_one_half_hour")
def test_a_bots_own_hold_is_read_as_over_reads_it_whatever_else_caps_it(api):
    """held_by_own names a bot exactly when over() says its own limit holds it: not when a company default it inherits
    for another window is met first, nor a bot under its own cap that a pool holds."""
    from backend import usage_limits

    store = api.app.state.store
    # Each bot's own $0 for the 30 minutes caps nothing and keeps the default off it; default_first takes the default.
    caps = {
        "own": {"daily_usd": 1, "per_30m_usd": 0},
        "default_first": {"daily_usd": 1},
        "under": {"weekly_usd": 5, "per_30m_usd": 0},
        "pooled": {"daily_usd": 5, "per_30m_usd": 0},
    }
    with store.transaction() as c:
        for slug, mine in caps.items():
            X.bot(c, slug)
            usage_limits.save_own(c, slug, mine, ANA)
            c.execute(
                "INSERT INTO usage_facts (source, run_id, bot_id, cost_nano, started_at, metered_at, created_at) "
                "VALUES ('estimate', ?, ?, ?, ?, ?, ?)",
                (H.new_id(), slug, 2 * 10**9, H.now(), H.now(), H.now()),
            )
        usage_limits.save_default(c, {"per_30m_usd": 1}, True, ANA)  # the 30 minutes come before the day
        usage_limits.save_caps(c, ("pool", usage_limits.COMPANY), {"daily_usd": 3}, ANA)
    with store.read() as c:
        held = usage_limits.held_by_own(c, usage_limits.own_many(c, list(caps)))
        over = {slug: usage_limits.over(c, slug) for slug in caps}
    assert over["default_first"]["cap_source"] == "company" and over["pooled"]["scope"] == usage_limits.COMPANY
    assert (
        held
        == {slug: met for slug, met in over.items() if met and met.get("cap_source") == "bot"}
        == {"own": over["own"]}
    )


@pytest.mark.usefixtures("inside_one_half_hour")
def test_a_default_for_a_window_after_a_bots_own_last_one_reads_no_spend_in_it(api, monkeypatch):
    """A bot whose last limit of its own is a day's reads its spend for the day alone: a month the company default
    sets for it cannot make its own hold, so its month of runs is never read."""
    from backend import usage_limits

    store = api.app.state.store
    with store.transaction() as c:
        X.bot(c, "daily")
        usage_limits.save_own(c, "daily", {"daily_usd": 1, "per_30m_usd": 0}, ANA)
        usage_limits.save_default(c, {"monthly_usd": 1}, True, ANA)
        c.execute(
            "INSERT INTO usage_facts (source, run_id, bot_id, cost_nano, started_at, metered_at, created_at) "
            "VALUES ('estimate', ?, 'daily', ?, ?, ?, ?)",
            (H.new_id(), 2 * 10**9, H.now(), H.now(), H.now()),
        )
    asked, real = [], usage_limits.bots_spent
    monkeypatch.setattr(
        usage_limits, "bots_spent", lambda c, bots, windows, sub: asked.append(windows) or real(c, bots, windows, sub)
    )
    with store.read() as c:
        held = usage_limits.held_by_own(c, usage_limits.own_many(c, ["daily"]))
        over = usage_limits.over(c, "daily")
    when = usage_limits.bounds(usage_limits.clock())
    assert asked == [[when["daily"][1:]]], asked
    assert held == {"daily": over} and over["period"] == "daily"


def test_ask_snoozes_seeks_the_askers_messages_by_conversation_and_sender(api):
    """Every Needs you read asks whether the bot that asked wrote on the task's thread after a snooze
    (waiting_on._ASK_SNOOZES). It seeks the asker's messages on messages_conv_sender_created, not each later message of
    the whole thread on messages_conversation tested for its sender."""
    from backend import waiting_on

    with api.app.state.store.read_transaction() as c:
        plan = [row[3] for row in c.execute("EXPLAIN QUERY PLAN " + waiting_on._ASK_SNOOZES, ("2026-01-01",))]
    assert any(
        line.startswith("SEARCH m USING COVERING INDEX messages_conv_sender_created (conversation_id=? AND sender_id=?")
        for line in plan
    ), plan


def test_a_build_reads_its_candidates_without_their_bodies(api):
    """Every open task is a candidate before the list knows which it shows: their waits are worked out from the slim
    rows, with each entry's number and title beside them, never the whole row (body, acceptance, checkpoint)."""
    from backend import waiting_on as W

    store = company(api, pages=3, questions=2, idle=2)
    seen = []
    with store.read_transaction() as c:
        c.set_trace_callback(seen.append)
        plates = W.needs_by_person(c)
        c.set_trace_callback(None)
    with store.read() as c:
        alone = W.needs_by_person(c)
    assert json.dumps(plates, sort_keys=True, default=str) == json.dumps(alone, sort_keys=True, default=str)
    assert any(item.get("title") for items in plates.values() for item in items)
    assert not [sql for sql in seen if sql.startswith("SELECT * FROM tasks WHERE id IN (SELECT value FROM json_each")]


def test_a_build_works_out_each_pinned_pages_key_once_and_reads_each_rubric_once(api, monkeypatch):
    """CPU, not statements (task #6168, sent back from Validate at p95 1,148 ms): one build works out the key a pinned
    page is judged under now once a pin (page_verdicts.key_now; priming the pages and reading each standing asked it
    twice), and matches each distinct rubric against Tico's checks once (pipeline_judges.check_of re-read every preset
    text for each of ~450 asks a build). More pages add no rubric parse; a write gives the next build keys of its own."""
    from backend import page_verdicts as PV
    from backend import pipeline_judges as PJ

    store = company(api, pages=4, questions=0, idle=0)
    PJ._split_text.cache_clear()
    counts = {"hash": 0, "texts": 0}
    rubric_hash, known_texts = PV.rubric_hash, PJ._known_texts

    def counted_hash(*a, **kw):
        counts["hash"] += 1
        return rubric_hash(*a, **kw)

    def counted_texts():
        counts["texts"] += 1
        return known_texts()

    monkeypatch.setattr(PV, "rubric_hash", counted_hash)
    monkeypatch.setattr(PJ, "_known_texts", counted_texts)

    def one_build():
        counts.update(hash=0, texts=0)
        items, _ = build(api, ANA, "snapshot")
        return items, dict(counts)

    with store.read() as c:
        pins = c.execute("SELECT count(*) FROM requirement_pages WHERE replaced_at IS NULL").fetchone()[0]
    first, few = one_build()
    assert 0 < few["hash"] <= pins, (few, pins)
    assert few["texts"] <= 3, few  # Spec page, Review page's "Reviewed", and a name: each parsed once
    more(store, pages=8, questions=0, idle=0, start=4)
    with store.read() as c:
        pins = c.execute("SELECT count(*) FROM requirement_pages WHERE replaced_at IS NULL").fetchone()[0]
    second, many = one_build()
    assert 0 < many["hash"] <= pins, (many, pins)
    assert many["texts"] == 0, many  # the same rubrics: nothing parsed again
    assert len(second) > len(first)
