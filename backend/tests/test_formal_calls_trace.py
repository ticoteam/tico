"""Recorded runs of the real Tico Meet call code (backend/modules/channels/calls/calls.py), checked against
formal/TicoMeetCallAccess.tla by scripts/check_formal.py (`everystate conform`, exit 0 with TicoMeetCallAccess.cfg).

The model has one participant: Ben, in a thread with Ana, who starts and ends the call. How the real system reads as
the model:

- allowed: Ben may read the thread. left, removed, mediaRemoved: his call_participants row's left_at, removed_at and
  media_removed_at are set; before he has a row he reads as left with his removal done (the model's initial state).
- inRoom: Ben is in the fake LiveKit room (FakeMedia.rooms): the token join hands out connects him; media.remove
  takes him out.
- dropPc: where _remove_from_room is for Ben (`removing` from its start, `calling` while media.remove is out).
- kickedAllowed: media.remove ran for Ben while his row was neither left nor removed.
- call: none until start_call makes it; live; `ended` from the End (ending_at) on.
- starting: start_recorder calls in flight; recorders: recorders started and not stopped.

The model's Revoke is two real steps: the thread loses Ben, and the next sweep's _keep_to_thread marks his row
removed. Nothing is observed between them, so the window between the two (up to one sweep) is not covered here."""

import threading

import pytest
from backend import threads
from backend.modules.channels.calls.calls import readable
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.calls import meet, thread  # noqa: F401
from backend.tests.helpers.formal_trace import Trace
from backend.tests.helpers.live_meetings import live  # noqa: F401
from backend.tests.helpers.parked import until_parked

SPEC = "TicoMeetCallAccess"
BEN = "human:ben"


class Run:
    """One call in Ana's thread, watched through its media port and its participant row."""

    def __init__(self, api, monkeypatch, name):
        self.api, self.store = api, api.app.state.store
        self.calls, self.media = api.app.state.calls, api.app.state.call_media
        self.cid = thread(api)
        self.call_id = None
        self.drop_pc, self.kicked, self.starting, self.recorders = "idle", False, 0, 0
        self.lock = threading.Lock()  # observations from a sweep thread and the test's own come one at a time
        self.trace = Trace(SPEC, name, self.state)
        self.hooks = {}  # "before_check": runs once Ben's removal has started; "during_remove": while LiveKit has it
        self._watch(monkeypatch)

    # --- the model's view

    def state(self):
        with self.store.read() as c:
            allowed = bool(readable(c, BEN, self.cid))
            call = row = None
            if self.call_id:
                call = c.execute("SELECT state,ending_at FROM calls WHERE id=?", (self.call_id,)).fetchone()
                row = c.execute(
                    "SELECT left_at,removed_at,media_removed_at FROM call_participants WHERE call_id=? AND actor=?",
                    (self.call_id, BEN),
                ).fetchone()
        room = self.media.rooms.get(f"tico-call-{self.call_id}", set())
        return {
            "allowed": allowed,
            "left": row is None or row["left_at"] is not None,
            "removed": row is not None and row["removed_at"] is not None,
            "mediaRemoved": row is None or row["media_removed_at"] is not None,
            "inRoom": BEN in room,
            "dropPc": self.drop_pc,
            "kickedAllowed": self.kicked,
            "call": "none"
            if call is None
            else "live"
            if call["state"] == "live" and not call["ending_at"]
            else "ended",
            "starting": self.starting,
            "recorders": self.recorders,
        }

    def observe(self, action):
        with self.lock:
            return self.trace.observe(action)

    def _active(self):
        with self.store.read() as c:
            row = c.execute(
                "SELECT left_at,removed_at FROM call_participants WHERE call_id=? AND actor=?", (self.call_id, BEN)
            ).fetchone()
        return bool(row) and row["left_at"] is None and row["removed_at"] is None

    # --- the real code, wrapped where the model's steps begin and end

    def _watch(self, monkeypatch):
        media, calls = self.media, self.calls
        start, stop, remove = media.start_recorder, media.stop_recorder, media.remove
        begin, keep, drop = calls.begin_media, calls._keep_to_thread, calls._remove_from_room
        drop_now = calls.drop_from_media

        def start_recorder(call_id, room, on_audio, on_quiet=None):
            # The call is stored: start_call's write (StartCall), or a second start of the same call (Replay).
            first = self.call_id is None
            self.call_id = self.call_id or call_id
            self.starting += 1
            self.observe("StartCall" if first else "Replay")
            if "during_start" in self.hooks:
                self.hooks.pop("during_start")()
            start(call_id, room, on_audio, on_quiet)
            self.recorders += 1

        def stop_recorder(call_id):
            stop(call_id)
            self.recorders = 0

        def begin_media(call_id):
            before = self.starting
            begin(call_id)
            if self.starting > before:  # start_recorder ran, and begin_media has seen it return
                self.starting -= 1
                self.observe("RecorderUp")

        def keep_to_thread(c, row, revoked, stale_bots):
            keep(c, row, revoked, stale_bots)
            if BEN in revoked:
                c.after_commit.append(lambda: self.observe("Revoke"))

        def media_remove(room, identity):
            if identity == BEN:
                self.drop_pc = "calling"
                self.observe("DropCheck")
                if "during_remove" in self.hooks:
                    self.hooks.pop("during_remove")()
                self.kicked = self.kicked or (BEN in self.media.rooms.get(room, set()) and self._active())
            remove(room, identity)

        def drop_from_media(call_id, actor):
            if actor == BEN:  # leave_call has stored the departure and now drops it from the room
                self.observe("Leave")
            return drop_now(call_id, actor)

        def remove_from_room(call_id, room, actor):
            if actor != BEN:
                return drop(call_id, room, actor)
            self.drop_pc = "removing"
            self.observe("DropRead")
            if "before_check" in self.hooks:
                self.hooks.pop("before_check")()
            done = drop(call_id, room, actor)
            called = self.drop_pc == "calling"
            self.drop_pc = "idle"
            self.observe("DropRemove" if called else "DropCheck")
            return done

        monkeypatch.setattr(media, "start_recorder", start_recorder)
        monkeypatch.setattr(media, "stop_recorder", stop_recorder)
        monkeypatch.setattr(media, "remove", media_remove)
        monkeypatch.setattr(calls, "begin_media", begin_media)
        monkeypatch.setattr(calls, "_keep_to_thread", keep_to_thread)
        monkeypatch.setattr(calls, "_remove_from_room", remove_from_room)
        monkeypatch.setattr(calls, "drop_from_media", drop_from_media)

    # --- the steps

    def start(self, key="formal-start", expected=200):
        r = self.api.post(
            f"/api/v2/threads/{self.cid}/calls",
            json={"title": "Acme launch call", "speak_replies": False},
            headers={**headers("ana-test"), "Idempotency-Key": key},
        )
        assert r.status_code == expected, r.text
        return r.json()

    def join(self, expected=200):
        answer = post(self.api, f"calls/{self.call_id}/join", {}, token="ben-test", expected=expected)
        if expected == 200:
            assert answer["token"], "join hands Ben a token to connect with"
            self.observe("Join")
        else:
            self.trace.unchanged("a refused join")
        return answer

    def leave(self):
        post(self.api, f"calls/{self.call_id}/leave", {}, token="ben-test")

    def owner(self, c):
        return self.calls.auth.identity_for_actor(c, "human:ana")

    def revoke(self):
        """Ben loses the thread; the call's next sweep takes him out of it (and out of the room)."""
        with self.store.transaction() as c:
            threads.remove_member(c, self.owner(c), self.cid, BEN)
        self.calls.sweep()

    def regrant(self):
        with self.store.transaction() as c:
            threads.add_member(c, self.owner(c), self.cid, BEN)
        return self.observe("Regrant")

    def end(self):
        post(self.api, f"calls/{self.call_id}/end", {})
        assert self.calls.settle()
        return self.observe("EndCall")

    def done(self):
        self.trace.save()
        return self.trace


@pytest.fixture
def run(meet, monkeypatch):  # noqa: F811 - the fixture imported above
    return lambda name: Run(meet, monkeypatch, name)


def test_a_revoked_participant_is_taken_out_and_cannot_rejoin_until_access_is_given_back(run):
    call = run("revoked-rejoin")
    call.start()
    assert call.trace.now["recorders"] == 1
    call.join()
    assert call.trace.now["inRoom"]
    call.revoke()
    state = call.trace.now
    assert (state["removed"], state["inRoom"], state["mediaRemoved"]) == (True, False, True)
    call.join(expected=404)
    call.regrant()
    call.join()
    assert not call.trace.now["kickedAllowed"]
    assert call.done().actions() == [
        "StartCall",
        "RecorderUp",
        "Join",
        "Revoke",
        "DropRead",
        "DropCheck",
        "DropRemove",
        "Regrant",
        "Join",
    ]


def test_leaving_takes_the_participant_out_of_the_room_at_once(run):
    call = run("leave")
    call.start()
    call.join()
    call.leave()
    state = call.trace.now
    assert (state["left"], state["inRoom"], state["mediaRemoved"]) == (True, False, True)
    call.join()
    assert call.done().actions() == [
        "StartCall",
        "RecorderUp",
        "Join",
        "Leave",
        "DropRead",
        "DropCheck",
        "DropRemove",
        "Join",
    ]


def test_a_stale_removal_spares_a_participant_who_rejoined_after_it_read_the_row(run):
    """The sweep reads Ben's departure; before its removal re-checks the row, his access is back and he rejoins. The
    re-check finds him in the call again and LiveKit is never asked to drop him."""
    call = run("rejoin-before-removal-check")
    call.start()
    call.join()

    def back_and_rejoined():
        call.regrant()
        call.join()

    call.hooks["before_check"] = back_and_rejoined
    call.revoke()
    assert not call.trace.now["kickedAllowed"] and call.trace.now["inRoom"]
    assert BEN not in [who for _, who in call.media.removed]
    assert call.done().actions() == [
        "StartCall",
        "RecorderUp",
        "Join",
        "Revoke",
        "DropRead",
        "Regrant",
        "Join",
        "DropCheck",
    ]


def test_a_rejoin_waits_for_a_removal_that_is_already_out(run):
    """LiveKit is dropping Ben's old connection when he rejoins: his join waits on his lock until the removal is
    stamped, so the removal never drops the new connection."""
    call = run("rejoin-while-removal-out")
    call.start()
    call.join()
    removing, release, go = threading.Event(), threading.Event(), threading.Event()
    order = []

    def held_by_livekit():
        removing.set()
        assert release.wait(10)
        order.append("remove")

    call.hooks["during_remove"] = held_by_livekit
    real_join = call.calls.join

    def join_after_the_lock(c, who, call_id):
        order.append("join")
        assert go.wait(10)
        return real_join(c, who, call_id)

    sweep = threading.Thread(target=call.revoke)
    sweep.start()
    assert removing.wait(10)
    call.regrant()
    call.calls.join = join_after_the_lock
    joiner = threading.Thread(target=lambda: post(call.api, f"calls/{call.call_id}/join", {}, token="ben-test"))
    joiner.start()
    try:
        until_parked("call_lock", "calls/calls.py", 1, or_else=lambda: bool(order))
    finally:
        release.set()
    sweep.join(10)
    assert not sweep.is_alive()
    go.set()
    joiner.join(10)
    assert not joiner.is_alive()
    del call.calls.join
    assert order == ["remove", "join"], "a rejoin went ahead while the removal of the old connection was out"
    call.observe("Join")
    assert call.trace.now["inRoom"] and not call.trace.now["kickedAllowed"]
    assert call.done().actions() == [
        "StartCall",
        "RecorderUp",
        "Join",
        "Revoke",
        "DropRead",
        "DropCheck",
        "Regrant",
        "DropRemove",
        "Join",
    ]


def test_a_replayed_start_starts_no_second_recorder_and_an_ended_call_keeps_none(run):
    call = run("replay-start")
    first = call.start(key="formal-replay")
    assert call.start(key="formal-replay")["id"] == first["id"]
    call.trace.unchanged("a replayed start")
    assert call.end()["recorders"] == 0
    call.start(key="formal-replay")
    call.trace.unchanged("a start replayed after the End")
    assert call.done().actions() == ["StartCall", "RecorderUp", "EndCall"]


def test_a_call_ended_while_its_recorder_starts_is_left_with_no_recorder(run):
    """Ana ends the call while LiveKit is still starting its recorder: when start_recorder returns, begin_media sees the
    End and stops it again."""
    call = run("end-while-recorder-starts")
    started, ended = threading.Event(), threading.Event()

    def end_meanwhile():
        started.set()
        assert ended.wait(30)

    call.hooks["during_start"] = end_meanwhile
    starter = threading.Thread(target=call.start)
    starter.start()
    assert started.wait(10)
    assert call.end()["starting"] == 1
    ended.set()
    starter.join(30)
    assert not starter.is_alive()
    state = call.trace.now
    assert (state["call"], state["starting"], state["recorders"]) == ("ended", 0, 0)
    assert call.call_id not in call.media.recorders
    with call.store.read() as c:
        assert c.execute("SELECT state FROM calls WHERE id=?", (call.call_id,)).fetchone()["state"] == "ended"
    assert call.done().actions() == ["StartCall", "EndCall", "RecorderUp"]
