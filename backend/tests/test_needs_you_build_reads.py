"""A Needs-you list served from a held build (backend/needs_cache.py): the next pages come from the build that gave
the first, and only to the person it was built for; a task made private after the first page leaves the next page; and
an ask about an older file version shows the file's title only to a reader of its current version.

Synthetic rows only: the fictional company (backend/tests/helpers/engine.py).
"""

import pytest

from backend import item_metadata as IM
from backend import needs_cache, needs_share, read_cache
from backend import person_asks
from backend import task_engine as E
from backend import task_pages as P
from backend import views as V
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
    """`pages` more specs for Ana to OK (the first one ever sent back once and attached again), `questions` more
    comments on tasks asking Ana (person_asks.mention: her Inbox's Threads, not Needs you) and `idle` more bots on no
    computer, numbered on from `start`."""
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
        for k, task_id in enumerate(tasks[start : start + questions], start):
            owner = E.task(c, task_id)["owner_id"]
            person_asks.mention(c, owner, task_id, ANA, f"Should note {k} go out on Friday?")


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
        row = E.task(c, task_id)
        shows = X.shown(c, bot=row["owner_id"])
        E.add_requirement(
            c,
            task_id,
            row["owner_id"],
            "ok",
            ANA,
            "OK shipping it on Monday?",
            seen_version=row["version"],
            shows=shows,
        )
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
