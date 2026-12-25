"""Wave 44B: Catch up's walk reads the reader's memberships, follows, pins and tasks as one list each, not once a root, and
a migrated Home's old readers are looked for in Homes alone. Each answer is compared with the one the SQL it replaces
gives (kept here as the oracle). Ben is the reader."""

import json

import pytest

from backend import thread_rail, threads
from backend.store import H
from backend.tests.helpers.api import get
from backend.tests.threads_e2e import make_group
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401 (each bot's id is its slug)

ANA, BEN, CARA = "human:ana", "human:ben", "human:cara"


# ------------------------------------------------------------------ the terms as they were
def old_in(names_sql):
    audience = thread_rail._audience()
    return (
        "(r.owner_id=:me OR EXISTS (SELECT 1 FROM thread_members im WHERE im.thread_id=r.id AND im.actor IN "
        f"({names_sql})) OR r.id IN (SELECT COALESCE(s.root_id,s.id) FROM thread_followers f JOIN conversations s ON "
        f"s.id=f.thread_id WHERE f.actor=:me AND f.following=1 AND {threads._SUBTREE_OPEN}) OR "
        f"({audience}<>'task' AND EXISTS (SELECT 1 FROM {threads._PARTICIPANTS.format(r='r')} WHERE value=:me)) OR "
        f"({audience}='task' AND r.task_id IS NOT NULL AND EXISTS (SELECT 1 FROM tasks pt WHERE pt.id=r.task_id "
        "AND (pt.owner_id=:me OR pt.requester_id=:me))))"
    )


OLD_PINNED = (
    "(EXISTS (SELECT 1 FROM thread_pins p WHERE p.thread_id=r.id AND p.actor=:me AND p.pinned=1) OR "
    "(r.pinned_for_everyone_at IS NOT NULL AND NOT EXISTS (SELECT 1 FROM thread_pins p WHERE p.thread_id=r.id "
    "AND p.actor=:me AND p.pinned=0)))"
)
OLD_UNMUTED = (
    "(r.id IN (SELECT value FROM json_each(:mentions)) OR NOT EXISTS (SELECT 1 FROM thread_followers mf "
    "WHERE mf.thread_id=r.id AND mf.actor=:me AND mf.notify='muted'))"
)


def use_old_reads(patched):
    passing, readable = thread_rail._passing, threads.readable_sql

    def old_passing(c, terms, args):
        return passing(c, [terms[0], OLD_UNMUTED] if len(terms) == 2 else terms, args)

    patched.setattr(thread_rail, "_in", old_in)
    patched.setattr(thread_rail, "PINNED_SQL", OLD_PINNED)
    patched.setattr(thread_rail, "_passing", old_passing)
    # The same check built whole, which still joins each old message to its Home.
    patched.setattr(threads, "readable_sql", lambda *a, **kw: readable(*a, **{**kw, "per_row": False}))


# ------------------------------------------------------------------ a workspace with each way in and out
@pytest.fixture
def roots(api, monkeypatch):
    """{name: root id}, each with something new for Ben to read. `LISTED` are the ones Catch up owes him."""
    group = "group:" + make_group(api, "Legal", people=["ben"])["id"]
    with api.app.state.store.transaction() as c:

        def room(name, audience="company", members=()):
            extra = {"members": list(members)} if audience == "members" else {}
            root = threads.create(c, ANA, title=name, audience=audience, **extra)["id"]
            return root, threads.post(c, ANA, root, "@ben please look" if "mentioned" in name else "Some news")

        def task(name, requester, owner):
            root = H.task_create(c, requester, name, "", owner, lint=False)["conversation_id"]
            threads.post(c, ANA if ANA in (requester, owner) else CARA, root, "Some news")
            return root

        def follow(root, **kw):
            threads.follow(c, threads.actor_viewer(c, BEN), root, **kw)

        made = {n: room(n, "members", [BEN])[0] for n in ("member", "muted", "muted mentioned")}
        made["group member"] = room("group member", "members", [group])[0]
        for n in ("stranger", "stranger mentioned", "pinned", "pinned muted", "everyone", "everyone unpinned"):
            made[n] = room(n)[0]
        made["everyone muted"] = room("everyone muted")[0]
        made["sub"], topic = room("sub")
        side = threads.sub_thread(c, ANA, topic["id"])["id"]
        threads.post(c, ANA, side, "More under it")
        made["sub closed"], topic = room("sub closed")
        shut = threads.sub_thread(c, ANA, topic["id"])["id"]
        follow(side)
        follow(shut)
        c.execute("UPDATE conversations SET closed_at=? WHERE id=?", (H.now(), shut))
        made["dm"] = threads.dm(c, CARA, [BEN])["id"]
        threads.post(c, CARA, made["dm"], "Call me")
        trio = threads.post(c, ANA, None, "Hello", start={"dm": [BEN, CARA], "title": "Trio"})
        made["trio"] = trio.get("thread_id") or trio["conversation_id"]
        made["task owned"], made["task asked"] = task("owned", ANA, BEN), task("asked", BEN, ANA)
        made["task other"], made["task addressed"] = task("other", ANA, CARA), task("addressed", ANA, CARA)
        # Addressed there once: a task's thread lists for its parties, whoever its stored participants name.
        c.execute(
            "UPDATE conversations SET participants=? WHERE id=?", (json.dumps([ANA, BEN]), made["task addressed"])
        )
        for n in ("muted", "muted mentioned", "pinned muted", "everyone muted"):
            follow(made[n], notify="muted")
        for n in ("pinned", "pinned muted"):
            thread_rail.pin(c, BEN, made[n])
        for n in ("everyone", "everyone unpinned", "everyone muted"):
            c.execute("UPDATE conversations SET pinned_for_everyone_at=? WHERE id=?", (H.now(), made[n]))
        thread_rail.unpin(c, BEN, made["everyone unpinned"])
        # Following marks what is there as read: with nothing read, only the terms leave a thread out.
        c.execute("UPDATE thread_followers SET last_read_seq=0 WHERE actor=?", (BEN,))
        # Two bots' Homes Ben may not read, each naming him: he was in the shared room that one of them was.
        for n, bot in (("home migrated", "bot:finance"), ("home closed", "bot:ops")):
            made[n] = threads.home(c, bot)["id"]
            said = threads.post(c, ANA, made[n], "@ben please look")
            if n == "home migrated":
                c.execute(
                    "UPDATE messages SET legacy_audience='shared:finance', restricted=1 WHERE id=?", (said["id"],)
                )
        # The same old message in a thread that is no Home opens it to nobody.
        made["old elsewhere"] = threads.create(c, ANA, title="Vault", audience="members", members=[ANA])["id"]
        said = threads.post(c, ANA, made["old elsewhere"], "Mine alone")
        c.execute("UPDATE messages SET legacy_audience='shared:finance' WHERE id=?", (said["id"],))

    hidden, homes = threads.Viewer.hidden_read, threads.Viewer.can_read_home
    bots = {"bot:finance", "bot:ops"}
    monkeypatch.setattr(
        threads.Viewer, "hidden_read", lambda v, c: set(hidden(v, c)) | bots if v.actor == BEN else hidden(v, c)
    )
    monkeypatch.setattr(
        threads.Viewer,
        "can_read_home",
        lambda v, c, owner: not (v.actor == BEN and owner in bots) and homes(v, c, owner),
    )
    monkeypatch.setattr(
        threads.Viewer, "shared_slugs", lambda v, c, slugs: {s for s in slugs if s == "finance" and v.actor == BEN}
    )
    return made


MENTIONED = {"muted mentioned", "stranger mentioned", "home migrated"}
LISTED = MENTIONED | {"member", "group member", "pinned", "everyone", "sub", "dm", "trio", "task owned", "task asked"}


def walk(api, actor):
    with api.app.state.store.read_transaction() as c:
        v = threads.actor_viewer(c, actor)
        return list(thread_rail._walk(c, v, thread_rail._flags(c, v)))


def answers(api):
    """Every reader's walk, and Catch up and its badge as the API gives them."""
    out = {("walk", actor): walk(api, actor) for actor in (ANA, BEN, CARA, "bot:ops")}
    for path in ("threads/catch-up?limit=50", "threads/catch-up/count", "threads/browse"):
        out |= {(path, who): get(api, path, who + "-test") for who in ("ana", "ben", "cara")}
    return out


def test_catch_up_lists_what_the_terms_asked_once_a_root_did(api, roots, monkeypatch):
    new = answers(api)
    with monkeypatch.context() as patched:
        use_old_reads(patched)
        old = answers(api)
    for asked, answer in old.items():
        assert new[asked] == answer, asked

    name = {root: n for n, root in roots.items()}
    walked = {name[item["row"]["id"]]: item["mention"] for item in new["walk", BEN] if item["row"]["id"] in name}
    assert set(walked) == LISTED
    assert {n for n, mention in walked.items() if mention} == MENTIONED
    listed = [item["thread"]["id"] for item in new["threads/catch-up?limit=50", "ben"]["items"]]
    assert {name[i] for i in listed if i in name} == LISTED


def test_a_migrated_home_opens_to_its_old_readers_and_no_other_thread_does(api, roots):
    with api.app.state.store.read_transaction() as c:
        for actor in (ANA, BEN, CARA, "bot:ops"):
            v = threads.actor_viewer(c, actor)

            def read(per_row, v=v):
                term = threads.readable_sql(c, v, "r", per_row=per_row)
                return {row[0] for row in c.execute(f"SELECT r.id FROM conversations r WHERE {term}")}

            assert read(True) == read(False), actor
            if actor == BEN:
                assert roots["home migrated"] in read(True)
                assert not {roots["home closed"], roots["old elsewhere"]} & read(True)


def test_the_walks_first_pass_looks_nothing_of_the_readers_up_once_a_root(api, roots, monkeypatch):
    real, asked = thread_rail._passing, []

    def spy(c, terms, args):
        asked.append(" ".join(terms))
        return real(c, terms, args)

    monkeypatch.setattr(thread_rail, "_passing", spy)
    assert walk(api, BEN)
    for table in ("thread_members", "thread_followers", "thread_pins", "tasks"):
        assert f"EXISTS (SELECT 1 FROM {table}" not in asked[0], table
    assert not any("JOIN conversations lr" in sql for sql in asked)
