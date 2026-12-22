"""Wave 12A: tabs that ask for the Inbox count together share one build with the read rate limit on, and a stalled HQ
holds no thread the database routes share and is asked for the pause bit once."""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import anyio.to_thread

from backend import company_billing, inbox, shared_reads
from backend.tests.helpers.wait import wait_for

ANA = {"Authorization": "Bearer ana-test"}


def test_two_tabs_share_one_inbox_count_with_the_read_rate_limit_on(api, monkeypatch):
    """The build ends only once the second request waits on it, so a second one held back by the limit fails here."""
    monkeypatch.setenv("TICO_READ_RATE_SECONDS", "1.0")  # as in production (conftest turns the limit off)
    building, joined, builds = threading.Event(), threading.Event(), []
    build = inbox.build

    class Flight(inbox._CountFlight):
        def __init__(self):
            super().__init__()
            wait = self.done.wait

            def join():
                joined.set()
                return wait()

            self.done.wait = join

    def held(*args, **kwargs):
        builds.append(1)
        building.set()
        assert joined.wait(10), "the second request never joined the first one's build"
        return build(*args, **kwargs)

    monkeypatch.setattr(inbox, "_CountFlight", Flight)
    monkeypatch.setattr(inbox, "build", held)
    with ThreadPoolExecutor(2) as tabs:
        first = tabs.submit(api.get, "/api/v2/inbox/count", headers=ANA)
        assert building.wait(10)
        second = tabs.submit(api.get, "/api/v2/inbox/count", headers=ANA)
        answers = [first.result(20), second.result(20)]
    assert [r.status_code for r in answers] == [200, 200]
    assert answers[0].json() == answers[1].json()
    assert len(builds) == 1
    assert shared_reads.of(api.app.state.store).joined == 0


@contextmanager
def _one_shared_thread(api):
    """The pool every ordinary route shares, down to a single thread."""

    async def resize(tokens):
        shared = anyio.to_thread.current_default_thread_limiter()
        before, shared.total_tokens = shared.total_tokens, tokens
        return before

    before = api.portal.call(resize, 1)
    try:
        yield
    finally:
        api.portal.call(resize, before)


def test_a_stalled_hq_leaves_the_database_routes_answering(api, monkeypatch):
    release, lane = threading.Event(), api.app.state.outbound_lanes["gateway"]

    def stall(*args):
        assert release.wait(10)
        return {"state": "paused", "record_only": False}

    monkeypatch.setattr(company_billing, "_pause", {})
    monkeypatch.setattr(company_billing, "read", stall)
    with _one_shared_thread(api), ThreadPoolExecutor(3) as pages:
        try:
            asked = [pages.submit(api.get, "/api/v2/bots/ops/pause-state", headers=ANA) for _ in range(3)]
            wait_for(lambda: lane.borrowed_tokens == 3, "three pause banners on the gateway lane")
            assert api.get("/api/v2/company/pause", headers=ANA).status_code == 200
            assert not any(page.done() for page in asked)
        finally:
            release.set()
        answers = [page.result(20) for page in asked]
    assert [(r.status_code, r.json()["company_paused"]) for r in answers] == [(200, True)] * 3
    assert lane.borrowed_tokens == 0


def test_callers_who_find_the_pause_bit_expired_ask_hq_once(monkeypatch):
    now, asked, failing = [1000.0], [], [False]

    def together(callers=8):
        """`paused` by every caller at once: HQ answers only after each has begun."""
        arrived = threading.Barrier(callers + 1)
        begun = threading.Event()

        class Key(str):
            def encode(self, *args):  # the first thing `paused` does with its key
                arrived.wait(10)
                return super().encode(*args)

        def hq(key, base):
            asked.append(base)
            assert begun.wait(10)
            if failing[0]:
                failing[0] = False
                raise OSError("HQ went away")
            return {"state": "paused", "record_only": False}

        monkeypatch.setattr(company_billing, "read", hq)
        with ThreadPoolExecutor(callers) as pool:
            calls = [pool.submit(company_billing.paused, Key("k1"), "https://gw.example") for _ in range(callers)]
            arrived.wait(10)
            begun.set()
            return [call.exception(20) or call.result() for call in calls]

    monkeypatch.setattr(company_billing, "_pause", {})
    monkeypatch.setattr(company_billing, "CLOCK", lambda: now[0])
    assert together() == [True] * 8 and len(asked) == 1
    now[0] += company_billing.PAUSE_TTL - 1
    assert together() == [True] * 8 and len(asked) == 1  # still kept
    now[0] += 1
    assert together() == [True] * 8 and len(asked) == 2  # expired: asked once more
    now[0] += company_billing.PAUSE_TTL
    failing[0] = True
    answers = together()  # the one who asked hears the error; the next asks anew and the rest share its answer
    assert len([a for a in answers if isinstance(a, OSError)]) == 1 and answers.count(True) == 7
    assert len(asked) == 4
