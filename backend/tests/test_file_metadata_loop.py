"""File previews' loop (backend/file_metadata.py `Metadata.periodic`, worker "media", backend/loops.py): a batch at once,
each a real pass against the test's own store. After a batch with files the next comes 0.1 s on; after an empty one, at
the first ring of `wake` (a loops.Bell) or 5 s on, then 0.1 s; after a failed one, 5 s then 0.1 s. The first pass of a
run clears old staging folders. The lifespan's stop, the service's own stop and a ring each end a rest at once.

The waits a pass asks for are recorded by stand-ins for the service stop's bell (the failed batch's rest and the pace)
and the wake bell's wait, or, where the point is what
ends a wait, run for real with an hour's length, so only the stop or the ring can end them before the test's deadline."""

import asyncio
import io
import os
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from backend import file_metadata, loops
from backend.app import create_app
from backend.blobs import register
from backend.tests.helpers.api import api_settings
from backend.tests.helpers.loops import HANG, offload, run

DAY = 86400


@pytest.fixture
def app(tmp_path):
    """Never served, so the server's own previews loop never runs: the test drives one."""
    app = create_app(api_settings(tmp_path))
    app.state.store.initialize()
    return app


def png(width=40, height=30):
    out = io.BytesIO()
    Image.new("RGB", (width, height), "teal").save(out, format="PNG")
    return out.getvalue()


def queued_picture(app):
    """A picture waiting for its preview, as an upload leaves it."""
    data = png()
    digest = app.state.blobs.put(data, "image/png")
    with app.state.store.transaction() as c:
        blob = register(c, SimpleNamespace(actor="human:ana"), digest, len(data), "plan.png", "image/png")
        c.execute("INSERT INTO blob_media(blob_id,media_state) VALUES(?,'pending')", (blob["id"],))
    return blob["id"]


def media_of(app, blob_id):
    with app.state.store.read() as c:
        return dict(c.execute("SELECT media_state,width,height FROM blob_media WHERE blob_id=?", (blob_id,)).fetchone())


def staging(app, name, age):
    """A staging folder left by a pass, `age` seconds old."""
    folder = app.state.blobs.directory / name
    folder.mkdir(parents=True)
    then = time.time() - age
    os.utime(folder, (then, then))
    return folder


class Waits:
    """Stand-ins for the loop's two waits: each records ("rest" | "bell", seconds) and the `stop_at`-th sets the stop,
    as the lifespan's way out would. `before(n)` runs before the n-th wait returns (1-based)."""

    def __init__(self, metadata, monkeypatch, stop_at, before=None):
        self.log, self.stop_at, self.before = [], stop_at, before or {}
        monkeypatch.setattr(metadata.stop.bell, "wait", self.wait("rest"))
        monkeypatch.setattr(metadata.wake, "wait", self.wait("bell"))

    def wait(self, kind):
        async def wait(stop, seconds):
            self.log.append((kind, seconds))
            step = self.before.get(len(self.log))
            if step:
                step()
            if len(self.log) >= self.stop_at:
                stop.set()
            return stop.is_set()

        return wait


def test_previews_pass_at_once_then_at_their_pace_after_a_batch_with_files_and_after_an_empty_one(app, monkeypatch):
    metadata = app.state.file_metadata
    blob_id = queued_picture(app)
    periodic = metadata.periodic()
    assert (periodic.name, periodic.wait_first, periodic.interval()) == ("media", False, 0.1)
    waits = Waits(metadata, monkeypatch, stop_at=3)
    run(periodic)
    # The first batch describes the picture: 0.1 s on. The second finds nothing: the bell, up to 5 s, then 0.1 s.
    assert waits.log == [("rest", 0.1), ("bell", 5), ("rest", 0.1)]
    assert media_of(app, blob_id) == {"media_state": "ready", "width": 40, "height": 30}, "a real pass described it"
    assert (periodic.passes, periodic.failures) == (2, 0)


def test_a_failed_batch_rests_five_seconds_then_the_pace_and_the_next_batch_still_runs(app, monkeypatch):
    metadata = app.state.file_metadata
    with app.state.store.transaction() as c:  # the batch's read fails where a broken database would fail it
        c.execute("ALTER TABLE blob_media RENAME TO gone_blob_media")
    periodic = metadata.periodic()
    waits = Waits(metadata, monkeypatch, stop_at=4)
    run(periodic)
    assert waits.log == [("rest", 5), ("rest", 0.1)] * 2, "each failure rests 5 s, then the pace"
    assert (periodic.passes, periodic.failures, periodic.last_error) == (2, 2, "OperationalError"), "the loop went on"


def test_a_good_batch_after_a_failed_one_is_back_at_its_pace(app, monkeypatch):
    metadata = app.state.file_metadata
    with app.state.store.transaction() as c:
        c.execute("ALTER TABLE blob_media RENAME TO gone_blob_media")

    def mend():
        with app.state.store.transaction() as c:
            c.execute("ALTER TABLE gone_blob_media RENAME TO blob_media")

    periodic = metadata.periodic()
    waits = Waits(metadata, monkeypatch, stop_at=4, before={2: mend})
    run(periodic)
    assert waits.log == [("rest", 5), ("rest", 0.1), ("bell", 5), ("rest", 0.1)]
    assert (periodic.passes, periodic.failures) == (2, 1)


def test_the_first_pass_of_each_run_clears_old_staging_folders_and_no_later_pass_does(app, monkeypatch):
    metadata = app.state.file_metadata
    old = staging(app, "media-old", 2 * DAY)
    recent = staging(app, "media-recent", 60)
    later = []

    def leave_another():
        later.append(staging(app, "media-later", 2 * DAY))

    Waits(metadata, monkeypatch, stop_at=3, before={1: leave_another})
    run(metadata.periodic())
    assert not old.exists() and recent.exists(), "a day-old staging folder goes; a recent one stays"
    assert later[0].exists(), "only the first pass clears"
    Waits(metadata, monkeypatch, stop_at=1)
    run(metadata.periodic())
    assert not later[0].exists(), "the next run of the lifespan clears again"


def test_a_failed_cleanup_is_dropped_and_the_batch_still_runs(app, monkeypatch):
    metadata = app.state.file_metadata
    blob_id = queued_picture(app)

    def cleanup_fails():
        raise OSError("the staging folder could not be read")

    monkeypatch.setattr(metadata, "cleanup", cleanup_fails)
    periodic = metadata.periodic()
    Waits(metadata, monkeypatch, stop_at=1)
    run(periodic)
    assert media_of(app, blob_id)["media_state"] == "ready"
    assert (periodic.passes, periodic.failures) == (1, 0), "as on main, a failed cleanup is not a failed pass"


def test_a_stopped_service_describes_nothing_and_its_loop_ends_by_itself(app, monkeypatch):
    metadata = app.state.file_metadata
    blob_id = queued_picture(app)
    metadata.stop.set()  # as a test quiets the previews, or as the way out of an earlier run left it
    batches = []
    batch = metadata.batch
    monkeypatch.setattr(metadata, "batch", lambda: batches.append(1) or batch())
    periodic = metadata.periodic()
    waits = Waits(metadata, monkeypatch, stop_at=99)

    async def go():
        stop = asyncio.Event()
        await asyncio.wait_for(periodic.run(stop, offload), HANG)
        return stop.is_set()

    assert asyncio.run(go()) is False, "the service's own stop ended the loop, not the lifespan's"
    assert waits.log == [] and periodic.passes == 1, "a stopped service rests no more, as on main"
    assert batches == [], "not even read: a stopped service's pass only clears staging folders, as on main"
    assert media_of(app, blob_id)["media_state"] == "pending"


# ----------------------------------------------------------------------------------- what ends a wait, for real
def resting(monkeypatch, metadata, quick_pace=False):
    """The real waits, an hour long, each telling `entered` (kind, seconds asked) as it begins. With `quick_pace`, the
    0.1 s rest after each batch returns at once instead, so a test can see the next batch."""
    entered = asyncio.Queue()
    monkeypatch.setattr(file_metadata, "IDLE_SECONDS", 3600)
    real_rest, real_bell = metadata.stop.bell.wait, metadata.wake.wait

    async def rest(stop, seconds):
        entered.put_nowait(("rest", seconds))
        if seconds == 0.1 and quick_pace:
            return stop.is_set()
        return await real_rest(stop, 3600 if seconds == 0.1 else seconds)

    async def bell(stop, seconds):
        entered.put_nowait(("bell", seconds))
        return await real_bell(stop, seconds)

    monkeypatch.setattr(metadata.stop.bell, "wait", rest)
    monkeypatch.setattr(metadata.wake, "wait", bell)
    return entered


def serve(periodic, steps):
    """Run `periodic` with real waits; `steps(stop, task)` drives it. Fails if it is still running at the deadline."""

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(periodic.run(stop, offload))
        await asyncio.wait_for(steps(stop, task), HANG)
        await asyncio.wait_for(task, HANG)

    asyncio.run(go())


def test_the_lifespan_stop_ends_an_idle_rest_at_once(app, monkeypatch):
    metadata = app.state.file_metadata
    entered = resting(monkeypatch, metadata)
    periodic = metadata.periodic()

    async def steps(stop, task):
        assert await entered.get() == ("bell", 3600)
        stop.set()

    serve(periodic, steps)
    assert periodic.passes == 1


def test_the_lifespan_stop_ends_the_rest_after_a_failed_batch_at_once(app, monkeypatch):
    metadata = app.state.file_metadata
    with app.state.store.transaction() as c:
        c.execute("ALTER TABLE blob_media RENAME TO gone_blob_media")
    entered = resting(monkeypatch, metadata)
    periodic = metadata.periodic()

    async def steps(stop, task):
        assert await entered.get() == ("rest", 3600)
        stop.set()

    serve(periodic, steps)
    assert (periodic.passes, periodic.failures) == (1, 1)


def test_a_ring_from_another_thread_ends_an_idle_rest_at_once_and_the_next_batch_takes_the_new_file(app, monkeypatch):
    metadata = app.state.file_metadata
    entered = resting(monkeypatch, metadata)
    periodic = metadata.periodic()
    queued = []

    def upload():  # a request on its own thread queues a picture, then rings
        queued.append(queued_picture(app))
        metadata.wake.set()

    async def steps(stop, task):
        assert await entered.get() == ("bell", 3600), "the first batch found nothing"
        ringer = threading.Thread(target=upload)
        ringer.start()
        assert await entered.get() == ("rest", 0.1), "the ring ended the bell's wait"
        await asyncio.to_thread(ringer.join)
        stop.set()  # ends the pace's rest; the loop stops before another batch

    serve(periodic, steps)
    assert periodic.passes == 1 and not metadata.wake.is_set(), "the rest took the ring"
    # The loop stopped in the pace's rest: the next run's first batch takes the picture the ring was for.
    waits = Waits(metadata, monkeypatch, stop_at=1)
    run(metadata.periodic())
    assert waits.log == [("rest", 0.1)] and media_of(app, queued[0])["media_state"] == "ready"


def test_a_ring_while_no_rest_waits_is_kept_for_the_next_rest(app, monkeypatch):
    metadata = app.state.file_metadata
    entered = resting(monkeypatch, metadata, quick_pace=True)
    metadata.wake.set()  # rung before the loop rests at all
    periodic = metadata.periodic()

    async def steps(stop, task):
        assert await entered.get() == ("bell", 3600)
        assert await entered.get() == ("rest", 0.1), "the kept ring ended the bell's wait at once"
        assert await entered.get() == ("bell", 3600), "a second batch ran, and the ring was taken"
        stop.set()

    serve(periodic, steps)
    assert periodic.passes == 2 and not metadata.wake.is_set()


def test_the_services_own_stop_and_a_ring_end_the_loop_without_the_lifespans_stop(app, monkeypatch):
    """How a test quiets the previews (test_chat_previews.py `worker`): stop the service, then ring. The bell's wait is
    real and an hour long; once the service is stopped no pace rest follows, as on main."""
    metadata = app.state.file_metadata
    monkeypatch.setattr(file_metadata, "IDLE_SECONDS", 3600)
    real_bell = metadata.wake.wait
    log, waiting = [], threading.Event()

    async def bell(stop, seconds):
        log.append(("bell", seconds))
        waiting.set()
        return await real_bell(stop, seconds)

    async def rest(stop, seconds):
        log.append(("rest", seconds))
        return stop.is_set()

    monkeypatch.setattr(metadata.wake, "wait", bell)
    monkeypatch.setattr(metadata.stop.bell, "wait", rest)
    periodic = metadata.periodic()

    def quiet():
        assert waiting.wait(HANG)
        metadata.stop.set()
        metadata.wake.set()

    async def go():
        stop = asyncio.Event()
        quieter = threading.Thread(target=quiet)
        quieter.start()
        await asyncio.wait_for(periodic.run(stop, offload), HANG)
        await asyncio.to_thread(quieter.join)
        return stop.is_set()

    assert asyncio.run(go()) is False, "the loop ended by itself; the lifespan's stop was never set"
    assert log == [("bell", 3600)] and periodic.passes == 1, "the stop ended it; no pace rest after"


def test_the_services_own_stop_ends_the_rest_after_a_failed_batch_at_once_and_a_queued_file_does_not(app, monkeypatch):
    # Main's failed batch waited on the service's own stop (`self.stop.wait(5)`), so stopping the previews ended it.
    metadata = app.state.file_metadata
    with app.state.store.transaction() as c:
        c.execute("ALTER TABLE blob_media RENAME TO gone_blob_media")
    entered = resting(monkeypatch, metadata)
    periodic = metadata.periodic()

    async def steps(stop, task):
        assert await entered.get() == ("rest", 3600)
        metadata.wake.set()  # a file queued during the back-off: it does not cut the 5 s short
        for _ in range(20):
            await asyncio.sleep(0)
        assert not task.done() and entered.empty(), "still in the failed batch's rest"
        stopper = threading.Thread(target=metadata.stop.set)  # as a test quiets the previews, from another thread
        stopper.start()
        await asyncio.to_thread(stopper.join)

    serve(periodic, steps)
    assert (periodic.passes, periodic.failures) == (1, 1), "the service's stop ended the loop in its back-off"
