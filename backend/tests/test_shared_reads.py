"""One person's identical slow reads run at most once a second, and never answer from before they arrived
(backend/shared_reads.py)."""

import asyncio
import sqlite3
import threading
from contextlib import contextmanager
from types import SimpleNamespace

from starlette.responses import JSONResponse, StreamingResponse

from backend import shared_reads

READ = "/api/v2/threads/catch-up"


def _request(method="GET", route_path=READ, who="human:ana", role="human", query=b""):
    class Identity(SimpleNamespace):
        def __repr__(self):
            return f"Identity({self.actor}, {self.role})"

    identity = Identity(role=role, via=None, support=None, view=None, actor=who)
    return SimpleNamespace(
        method=method,
        state=SimpleNamespace(identity=identity, delegation=None),
        path_params={},
        headers={},
        url=SimpleNamespace(path=route_path),
        scope={"query_string": query},
    )


class Reads:
    """A read that stays open until `release()`, counting how many ran; `own()` is one request's compute, as
    backend/names.py makes one per request."""

    def __init__(self, stream=False):
        self.ran = 0
        self.gate = asyncio.Event()
        self.stream = stream

    def release(self):
        self.gate.set()

    def own(self):
        async def compute():
            self.ran += 1
            n = self.ran
            await self.gate.wait()
            return StreamingResponse(iter([b"x"])) if self.stream else JSONResponse({"n": n})

        return compute


def _clock(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(shared_reads, "clock", lambda: now[0])
    return now


async def _arrive(reads, n, key, limiter, seconds=1.0):
    """n identical requests, each with its own compute; returns their tasks once all have arrived."""
    tasks = [asyncio.create_task(limiter.answer(key, reads.own(), seconds)) for _ in range(n)]
    for _ in range(5):
        await asyncio.sleep(0)
    return tasks


def test_ten_identical_reads_at_once_run_twice_at_most(monkeypatch):
    now = _clock(monkeypatch)

    async def run():
        limiter, reads = shared_reads.SharedReads(), Reads()
        key = shared_reads.key_of(_request(), READ)
        first = await _arrive(reads, 1, key, limiter)
        rest = await _arrive(reads, 9, key, limiter)  # they arrive while the first runs: they wait for the next read
        assert reads.ran == 1
        now[0] += 0.4
        reads.release()
        assert (await first[0]).body == b'{"n":1}'
        assert reads.ran == 1
        now[0] += 0.6  # the queued read begins no sooner than a second after the first
        answers = await asyncio.gather(*rest)
        assert reads.ran == 2 and {a.body for a in answers} == {b'{"n":2}'}
        assert len({id(a) for a in answers}) == 9  # each its own copy

    asyncio.run(run())


def test_a_read_never_answers_with_a_read_begun_before_it_arrived(monkeypatch):
    now = _clock(monkeypatch)

    async def run():
        limiter, reads = shared_reads.SharedReads(), Reads()
        key = shared_reads.key_of(_request(), READ)
        first = await _arrive(reads, 1, key, limiter)
        late = await _arrive(reads, 1, key, limiter)
        now[0] += 0.4
        reads.release()
        await first[0]
        assert reads.ran == 1 and not late[0].done()  # it does not take the first read's answer

    asyncio.run(run())


def test_a_read_a_second_later_runs_at_once(monkeypatch):
    now = _clock(monkeypatch)

    async def run():
        limiter, reads = shared_reads.SharedReads(), Reads()
        reads.release()
        key = shared_reads.key_of(_request(), READ)
        await limiter.answer(key, reads.own(), 1.0)
        now[0] += 1.0
        await limiter.answer(key, reads.own(), 1.0)
        assert reads.ran == 2 and limiter.joined == 0

    asyncio.run(run())


def test_a_quick_read_is_held_back_ten_times_as_long_as_it_takes(monkeypatch):
    now = _clock(monkeypatch)

    async def run():
        limiter, waits = shared_reads.SharedReads(), []

        async def sleep(seconds):
            waits.append(round(seconds, 3))
            now[0] += seconds

        async def quick():
            now[0] += 0.002
            return JSONResponse({})

        monkeypatch.setattr(shared_reads.asyncio, "sleep", sleep)
        key = shared_reads.key_of(_request(), READ)
        await limiter.answer(key, quick, 1.0)
        await limiter.answer(key, quick, 1.0)  # right after: waits 18 ms, not the rest of a second
        assert waits == [0.018] and limiter.joined == 1
        now[0] += 0.02
        await limiter.answer(key, quick, 1.0)
        assert waits == [0.018] and limiter.computed == 2

    asyncio.run(run())


def test_an_earlier_reads_timer_keeps_a_slot_whose_wait_is_not_over(monkeypatch):
    now = _clock(monkeypatch)

    async def run():
        limiter, key = shared_reads.SharedReads(), shared_reads.key_of(_request(), READ)

        async def slow():
            now[0] += 0.4
            return JSONResponse({})

        await limiter.answer(key, slow, 1.0)
        slot = limiter._slots[key]
        limiter._drop(key, slot)  # another read's timer, 0.6 s before the next read may begin
        assert limiter._slots[key] is slot
        now[0] += 0.6
        limiter._drop(key, slot)
        assert key not in limiter._slots

    asyncio.run(run())


def test_who_and_what_decide_whether_reads_are_limited_together():
    assert shared_reads.key_of(_request(who="human:ana"), READ) != shared_reads.key_of(_request(who="human:ben"), READ)
    assert shared_reads.key_of(_request(query=b"a=1"), READ) != shared_reads.key_of(_request(query=b"a=2"), READ)
    assert shared_reads.key_of(_request(method="POST"), READ) is None
    assert shared_reads.key_of(_request(role="runner"), READ) is None
    assert shared_reads.key_of(_request(), "/api/v2/events") is None
    assert shared_reads.key_of(_request(), "/healthz") is None
    assert shared_reads.key_of(_request(), "/api/v2/bots") is not None


def test_a_streamed_answer_is_never_handed_to_another_request(monkeypatch):
    now = _clock(monkeypatch)

    async def run():
        limiter, reads = shared_reads.SharedReads(), Reads(stream=True)
        key = shared_reads.key_of(_request(), READ)
        first = await _arrive(reads, 1, key, limiter)
        rest = await _arrive(reads, 2, key, limiter)
        reads.release()
        await first[0]
        now[0] += 1.0
        await asyncio.gather(*rest)
        assert reads.ran == 3  # the queued read's creator, then the other request on its own

    asyncio.run(run())


def test_the_limit_is_off_below_zero(monkeypatch):
    monkeypatch.setenv("TICO_READ_RATE_SECONDS", "-1")
    calls = []

    async def compute():
        calls.append(1)
        return JSONResponse({})

    async def run():
        store = SimpleNamespace()
        request = SimpleNamespace(**vars(_request()))
        await asyncio.gather(*(shared_reads.answer(store, request, READ, compute) for _ in range(3)))
        assert len(calls) == 3

    asyncio.run(run())


def test_acl_epoch_read_runs_off_the_event_loop_and_invalidates_slots(monkeypatch):
    monkeypatch.setenv("TICO_READ_RATE_SECONDS", "1.0")
    now = _clock(monkeypatch)
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute("CREATE TABLE acl_epoch (id INTEGER PRIMARY KEY, value INTEGER NOT NULL)")
    conn.execute("INSERT INTO acl_epoch (id, value) VALUES (1, 1)")
    conn.commit()
    read_threads: list[int | None] = []

    async def run():
        loop = asyncio.get_running_loop()
        loop_thread = threading.current_thread().ident
        first_started = asyncio.Event()
        second_read = asyncio.Event()

        class Store:
            @contextmanager
            def read(self):
                read_threads.append(threading.current_thread().ident)
                yield conn
                if len(read_threads) == 2:
                    loop.call_soon_threadsafe(second_read.set)

        store = Store()
        reads = Reads()
        request = _request()

        async def first_compute():
            first_started.set()
            return await reads.own()()

        # First call at epoch 1 runs _acl_epoch on a worker thread, and a concurrent second call coalesces.
        first = asyncio.create_task(shared_reads.answer(store, request, READ, first_compute))
        await first_started.wait()
        assert reads.ran == 1

        second = asyncio.create_task(shared_reads.answer(store, request, READ, reads.own()))
        await second_read.wait()
        while shared_reads.of(store).joined < 1:
            await asyncio.sleep(0)
        assert shared_reads.of(store).joined == 1

        # Bumping acl_epoch immediately starts a fresh slot even while epoch 1's slot is still gated.
        conn.execute("UPDATE acl_epoch SET value = 2 WHERE id = 1")
        conn.commit()

        async def fresh_compute():
            return JSONResponse({"epoch": 2})

        fresh = await shared_reads.answer(store, request, READ, fresh_compute)
        assert fresh.body == b'{"epoch":2}'
        assert not first.done() and not second.done()

        # Advance the fake clock before releasing so `second` does not wait on a real-time 1 s sleep.
        now[0] += 1.0
        reads.release()
        assert (await first).body == b'{"n":1}'
        assert (await second).body == b'{"n":2}'
        assert len(read_threads) == 3
        assert loop_thread not in read_threads

    try:
        asyncio.run(run())
    finally:
        conn.close()
