"""Wave 18A: the Inbox's walk sets aside the roots it is sure to drop before it reads a message of them. Each list is
compared with the one built without the change. Ben is the reader."""

import json

from backend import inbox, inbox_pass, thread_rail, threads
from backend import inbox_threads as IT
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import unrelated_task_managers
from backend.tests.helpers.thread_seed import members_thread, say

BEN = "human:ben"
WHO = Identity(BEN, "human", "ben@acme.example")


def read_inbox(api, count_only=False):
    """((the Threads lane's cards in order, partial, full), the SQLite steps it took), as a request reads it."""
    steps = [0]

    def step():
        steps[0] += 1

    store = api.app.state.store
    with store.read_transaction() as c:
        c.set_progress_handler(step, 10)
        try:
            built = inbox.build(c, api.app.state.auth, WHO, store, lane="threads", count_only=count_only)
        finally:
            c.set_progress_handler(None, 0)
    return (list(built.by_ref.values()), built.partial, built.full), steps[0] * 10


def listed(answer):
    return {card["thread_id"] for card in answer[0]}


def room(api, title, text="Any news on the lease?"):
    root = members_thread(api, members=(BEN,), title=title)
    say(api, root, text)
    return root


def task(api, title):
    with api.app.state.store.transaction() as c:
        return H.task_create(c, "human:ana", title, "Details.", BEN, lint=False)


def finish(api, made):
    with api.app.state.store.transaction() as c:
        H.task_done(c, "human:ana", made["id"], "Done.", seen_version=H.task(c, made["id"])["version"])


def mark(api, root, **fields):
    with api.app.state.store.transaction() as c:
        version = IT.versions(c, [root])[root]
        row = {"id": H.new_id(), "person_id": BEN, "item_ref": "thread:" + root, "by": BEN}
        row |= {"created_at": H.now(), "updated_at": H.now(), **fields}
        row |= {k: version for k, v in fields.items() if v == "version"}
        row |= {"state_at": H.now()} if "state" in fields else {}
        c.execute(f"INSERT INTO inbox_marks ({','.join(row)}) VALUES ({','.join('?' * len(row))})", [*row.values()])


def test_finished_and_done_roots_are_set_aside_before_the_walk_looks_for_new_messages(api, monkeypatch):
    dropped, active = set(), {room(api, f"Open {n}") for n in range(2)}
    for n in range(10):
        made = task(api, f"Finished {n}")
        finish(api, made)
        say(api, made["conversation_id"], "A word after the finish", actor="human:ana")
        done = room(api, f"Done {n}")
        mark(api, done, state="done", at_version="version")
        dropped |= {made["conversation_id"], done}
    real, asked = thread_rail._passing, []

    def spy(c, terms, args):
        if any(":history" in term for term in terms):
            asked.append((terms, set(json.loads(args["maybe_new"]))))
        return real(c, terms, args)

    read_inbox(api)  # what a snapshot shares with the next is read before counting
    monkeypatch.setattr(thread_rail, "_passing", spy)
    read_inbox(api)
    [([new], roots)] = asked
    assert active <= roots and not dropped & roots

    def new_first(c, terms, args):  # the order before: something new, then the finished and Done roots
        if terms == [new]:
            return args["maybe_new"]
        return real(c, [*terms, new] if len(terms) == 2 else terms, args)

    monkeypatch.setattr(thread_rail, "_passing", real)
    answer, after = read_inbox(api)
    monkeypatch.setattr(thread_rail, "_passing", new_first)
    old, before = read_inbox(api)
    print(f"settled before new: {before} -> {after} steps")
    assert answer == old and listed(answer) == active
    assert after < before


def test_old_off_and_unmentioned_roots_are_set_aside_and_every_spared_one_stays(api, monkeypatch):
    store = api.app.state.store
    fresh = room(api, "Fresh")
    old = {name: room(api, name) for name in ("stale", "pinned", "snoozed", "woken", "kept", "passed", "sub")}
    old["mentioned"] = room(api, "mentioned", "@ben any news?")
    with store.transaction() as c:
        old["dm"] = threads.dm(c, "human:cara", [BEN])["id"]
        assert threads.audience_of(threads.thread_row(c, old["dm"])) == "personal"
    say(api, old["dm"], "Call me when you can.")
    under = say(api, old["sub"], "A topic")
    mark(api, old["pinned"], pinned=1)
    mark(api, old["snoozed"], state="snoozed", at_version="version", until=H.shift(H.now(), days=3))
    mark(api, old["woken"], state="snoozed", at_version="version", until=H.shift(H.now(), hours=-1))
    mark(api, old["kept"], kept_version="version")
    monkeypatch.setattr(inbox_pass, "active_passed_thread_refs", lambda *a: {"thread:" + old["passed"]})

    channels, now = {}, H.now()
    with store.transaction() as c:
        for name in ("off", "quiet", "named", "all"):
            root = channels[name] = threads.create(c, "human:ana", audience="company", title="#" + name)["id"]
            c.execute(
                "INSERT INTO slack_thread_links(id,thread_id,channel_ref,channel_id,channel_name,state,linked_by,"
                "created_at,updated_at) VALUES (?,?,?,?,?,'active','human:ana',?,?)",
                ("lnk-" + name, root, "#" + name, "C0" + name, name, now, now),
            )
            c.execute(
                "INSERT INTO thread_followers(id,thread_id,actor,following,notify,reason,created_at,updated_at) "
                "VALUES (?,?,?,1,'live','manual',?,?)",
                ("fl-" + name, root, BEN, now, now),
            )
            threads.post(c, "human:ana", root, "@ben please check" if name == "named" else "Deploy is out")
        modes = {f"slack:{channels['off']}": "off", f"slack:{channels['all']}": "all"}
        c.execute(
            "INSERT INTO preferences(actor,key,value,updated_at) VALUES (?,?,?,?)",
            (BEN, inbox.SOURCES_PREF, json.dumps({"modes": modes}), now),
        )
        at = H.shift(now, days=-(IT.INBOX_MAX_AGE_DAYS + 5))
        for root in old.values():
            c.execute(
                "UPDATE conversations SET created_at=?, updated_at=?, last_message_at=? WHERE id=?", (at, at, at, root)
            )
            c.execute("UPDATE messages SET created_at=? WHERE conversation_id=?", (at, root))
        sub = threads.sub_thread(c, "human:cara", under["id"])["id"]
    say(api, sub, "One more on this topic")

    read, real = [], thread_rail._readable_new
    monkeypatch.setattr(
        thread_rail, "_readable_new", lambda c, v, roots, *a: read.extend(roots) or real(c, v, roots, *a)
    )
    dropped = {old["stale"], channels["off"], channels["quiet"]}
    spared = {fresh, channels["named"], channels["all"], *old.values()} - dropped
    read_inbox(api)  # what a snapshot shares with the next is read before counting
    new = {count_only: read_inbox(api, count_only) for count_only in (False, True)}
    assert not dropped & set(read) and {fresh, old["sub"], old["dm"], old["kept"], channels["all"]} <= set(read)
    read.clear()
    monkeypatch.setattr(IT, "_walk_settler", lambda c, settled, *a: settled)
    for count_only, (answer, after) in new.items():
        was, before = read_inbox(api, count_only)
        print(f"count_only={count_only}: {before} -> {after} steps")
        assert answer == was and answer[1] is False
        assert listed(answer) == spared
    assert dropped <= set(read)  # each had something new: only the change keeps it from being read


def test_only_a_root_with_an_at_the_reader_may_not_read_is_checked_again_for_a_finished_task(api, monkeypatch):
    with api.app.state.store.transaction() as c:
        unrelated_task_managers(c)
        secret = H.task_create(c, "human:cara", "Private plan", "", "human:cara", private=True, lint=False)["id"]
    monkeypatch.setattr(thread_rail, "CATCH_UP_BATCH", 1)  # the walk is still open while each of its roots is decided
    walked, asked, walking = [], [], [False]
    real_walk, real_finished = thread_rail._walk, IT._finished_tasks

    def walk(*args, **kw):
        for it in real_walk(*args, **kw):
            walked.append(it["row"]["id"])
            walking[0] = True
            yield it
        walking[0] = False

    def finished_tasks(c, ids):
        ids = [i for i in ids if i]
        if walking[0]:
            asked.extend(ids)
        return real_finished(c, ids)

    monkeypatch.setattr(thread_rail, "_walk", walk)
    monkeypatch.setattr(IT, "_finished_tasks", finished_tasks)

    def unreadable_at(root):
        mid = say(api, root, "@ben the private numbers", actor="human:ana")["id"]
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE messages SET restricted=1, refs=? WHERE id=?", (json.dumps({"task": secret}), mid))

    going, after = task(api, "Going"), task(api, "Asked after")
    say(api, going["conversation_id"], "How is it going?", actor="human:ana")
    finish(api, after)
    say(api, after["conversation_id"], "@ben one more thing", actor="human:ana")
    kept = {going["conversation_id"], after["conversation_id"], room(api, "Room")}
    assert listed(read_inbox(api)[0]) == kept <= set(walked) and asked == []

    # Neither has an @ he may read from after the finish: one has none at all, the other only an earlier one.
    never, early = task(api, "Never"), task(api, "Early")
    say(api, early["conversation_id"], "@ben before the finish", actor="human:ana")
    for made in (never, early):
        finish(api, made)
        unreadable_at(made["conversation_id"])
        say(api, made["conversation_id"], "Thanks all", actor="human:ana")  # after it: his mark starts at his first @
    walked.clear()
    assert listed(read_inbox(api)[0]) == kept
    assert {never["conversation_id"], early["conversation_id"]} <= set(walked)
    assert set(asked) == {never["id"], early["id"]}
