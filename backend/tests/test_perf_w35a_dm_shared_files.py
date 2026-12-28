"""Opening a DM, sharing files already in Tico and checking an edit each read what they need together. The first two run
while the write lock is held, so their statements must not grow with the actor's DMs or with the files shared."""

import pytest

from backend import secret_drop, thread_create, threads
from backend.store import H, Problem
from backend.tests.helpers.api import headers, post, put
from backend.tests.helpers.files import publish
from backend.tests.helpers.page_audience import promoted
from backend.tests.helpers.pins import patch
from backend.tests.helpers.task_privacy_reads import traced
from backend.tests.slug_ids import bot_ids_are_their_slugs  # noqa: F401  (each bot's id is its slug)
from backend.thread_api import shared_files

ANA, BEN, CARA, OPS = "human:ana", "human:ben", "human:cara", "bot:ops"
# A made-up key, split so this file holds none.
KEY = "".join(["gh", "p_", "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3z"])


def dm_row(c, tid, members, seq, **columns):
    row = {"id": tid, "kind": "chat", "audience": "personal", "last_seq": seq, "created_at": H.now(), **columns}
    c.execute(f"INSERT INTO conversations({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))
    c.executemany(
        "INSERT INTO thread_members(id,thread_id,actor,added_by,created_at,updated_at) VALUES(?,?,?,?,'t','t')",
        [(H.new_id(), tid, actor, ANA) for actor in members],
    )


def find(api, others):
    """The DM found, and how many statements that read thread_members ran."""

    def look():
        with api.app.state.store.read() as c:
            return thread_create._find_dm(c, ANA, others, False)

    found, statements = traced(api, look)
    return found, sum("thread_members" in s for s in statements)


def test_the_latest_open_dm_with_exactly_these_members_is_found_in_one_statement(api):
    with api.app.state.store.transaction() as c:
        dm_row(c, "older", [ANA, BEN], 10)
        dm_row(c, "newer", [ANA, BEN], 20)
        dm_row(c, "group", [ANA, BEN, CARA], 30)
        # Each is more recent than the match, and is not it: closed, archived, more or fewer people, or not Ana's.
        dm_row(c, "closed", [ANA, BEN], 90, closed_at=H.now())
        dm_row(c, "archived", [ANA, BEN], 91, archived_at=H.now())
        dm_row(c, "alone", [ANA], 92)
        dm_row(c, "same-size", [ANA, CARA], 93)
        dm_row(c, "bens", [BEN, CARA], 94)
        dm_row(c, "company", [ANA, BEN], 95, audience="members")
    assert find(api, [BEN]) == ("newer", 1)
    assert find(api, [CARA, BEN]) == ("group", 1)
    assert find(api, [OPS]) == (None, 1)

    with api.app.state.store.transaction() as c:
        for n in range(12):
            dm_row(c, f"group-{n}", [ANA, BEN, f"human:p{n}"], 100 + n)
        c.execute("UPDATE conversations SET last_seq=21 WHERE id='older'")
    assert find(api, [BEN]) == ("older", 1)
    assert find(api, [OPS]) == (None, 1)


@pytest.fixture
def shared(api):
    """A page and three files, all read by Ben."""
    page, attempt = promoted(api)
    files = []
    for n in range(3):
        made = publish(api, attempt, name=f"plan-{n}.md", text=f"# Plan {n}")
        assert made.status_code == 200, made.text
        files.append(made.json()["file"]["id"])
    return page, files


def share(api, refs, token="ben-test"):
    """The items the refs become and the statements that made them, in a write that is rolled back."""
    who = api.app.state.auth.settings.test_identities[token]

    def run():
        with api.app.state.store.transaction() as c:
            return shared_files(c, api.app.state.files, who, refs)

    return traced(api, run)


def test_shared_files_keep_their_order_and_link_only_pages(api, shared):
    page, (one, two, _) = shared
    thread = post(api, "threads", {"title": "Plans", "audience": "members"}, "ben-test")
    refs = [f"{one}@1", {"ref": f"{page}@1", "title": "The week"}, f"{two}@1", f"{one}@1"]
    sent = post(api, f"threads/{thread['id']}/messages", {"text": "See these", "attachments": refs}, "ben-test")
    with api.app.state.store.read() as c:
        items = H.message(c, sent["id"])["refs"]["attachments"]
    assert [i["name"] for i in items] == ["plan-0.md", "weekly.html", "plan-1.md", "plan-0.md"]
    assert (items[1]["file_id"], items[1]["ref"], items[1]["title"]) == (page, f"{page}@1", "The week")
    copies = [items[0], items[2], items[3]]
    assert all("file_id" not in i for i in copies)
    assert len({i["id"] for i in copies}) == 3  # a file named twice is two copies, each the message's own
    for item, text in zip(copies, ("# Plan 0", "# Plan 1", "# Plan 0"), strict=True):
        assert api.get(item["url"], headers=headers("ben-test")).text == text


def test_the_first_file_one_may_not_open_is_named_and_nothing_is_copied(api, shared):
    _, (one, two, three) = shared
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_files SET archived=1 WHERE id=?", (three,))
        before = c.execute("SELECT COUNT(*) FROM blobs").fetchone()[0]
    huge = f"missing@{10**25}"
    for refs, named, token in (
        ([f"{one}@1", f"{three}@1", "missing@1"], f"{three}@1", "ben-test"),
        ([f"{one}@1", "missing@1", f"{three}@1"], "missing@1", "ben-test"),
        ([f"{one}@1", f"{one}@2"], f"{one}@2", "ben-test"),
        ([huge], huge, "ben-test"),
        ([f"{two}@1"], f"{two}@1", "cara-test"),  # made in Ben's chat with ops
    ):
        with pytest.raises(Problem) as refused:
            share(api, refs, token)
        assert (refused.value.status, refused.value.code) == (404, "not_found")
        assert f"File {named} is not one you can open" in refused.value.detail
    with api.app.state.store.read() as c:
        assert c.execute("SELECT COUNT(*) FROM blobs").fetchone()[0] == before


def test_files_are_read_together_however_many_are_shared(api, shared):
    page, files = shared

    def reads(refs):
        items, statements = share(api, refs)
        assert len(items) == len(refs)
        direct = (
            "SELECT * FROM bot_files WHERE id",
            "SELECT v.* FROM json_each",
            "SELECT f.* FROM bot_files f",
        )
        return [sum(s.startswith(start) for s in statements) for start in direct], statements

    few, _ = reads([f"{files[0]}@1", f"{page}@1"])
    many, statements = reads([f"{fid}@1" for fid in (*files, page, files[0])])
    assert few == many == [1, 1, 1]
    assert not any("AS blob_digest" in s for s in statements)  # files.stored_version, the same row again
    assert share(api, [])[0] == []


@pytest.fixture
def tools_dm(api):
    put(api, "page-owners/tools", {"bot": "ops"})
    dm = post(api, "threads/dm", {"members": [OPS]})
    return post(api, f"threads/{dm['id']}/messages", {"text": "Which tools do we use?"})


def body(api, message):
    with api.app.state.store.read() as c:
        return H.message(c, message["id"])["body"]


def test_an_edit_checks_its_author_and_its_text_in_one_snapshot(api, tools_dm, monkeypatch):
    seen = []

    def watch(owner, name, note):
        original = getattr(owner, name)

        def recorded(*args, **kwargs):
            seen.append(note(args))
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, recorded)

    watch(api.app.state.store, "_take", lambda args: "checkout")
    watch(threads, "_own_say", lambda args: ("author", args[0].in_transaction))
    watch(secret_drop, "refuse", lambda args: ("text", args[0].in_transaction))
    edited = patch(api, "messages/" + tools_dm["id"], {"text": "Which tools do we pay for?"})
    assert edited["body"] == body(api, tools_dm) == "Which tools do we pay for?"
    first = seen.index(("author", True))
    assert seen[first - 1 : first + 2] == ["checkout", ("author", True), ("text", True)]


def test_a_refused_edit_changes_nothing(api, tools_dm):
    path = "messages/" + tools_dm["id"]
    assert patch(api, path, {"text": "for github " + KEY}, expected=422)["error"]["code"] == "looks_like_key"
    # A message Cara cannot read is not found; one she reads and did not write is refused.
    assert patch(api, path, {"text": "Mine now"}, "cara-test", expected=404)["error"]["code"] == "not_found"
    assert body(api, tools_dm) == "Which tools do we use?"
    company = post(api, "threads", {"title": "All hands", "audience": "company", "body": "Hello"})
    with api.app.state.store.read() as c:
        mid = c.execute("SELECT id FROM messages WHERE conversation_id=?", (company["id"],)).fetchone()[0]
    assert (
        patch(api, "messages/" + mid, {"text": "Mine now"}, "cara-test", expected=403)["error"]["code"] == "forbidden"
    )
