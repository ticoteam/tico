import io

from PIL import Image

from backend.tests.helpers.api import headers, setup_attempt  # noqa: F401
from backend.tests.helpers.team_icon import image


def test_icon_owner_rights_public_png_cache_and_replacement(api):
    assert api.get("/api/v2/team/icon").status_code == 404
    for token in ("ben-test", "cara-test"):
        assert api.post("/api/v2/team/icon", content=image(), headers=headers(token)).status_code == 403
    _, _, attempt = setup_attempt(api, "assistant")
    assert api.post("/api/v2/team/icon", content=image(), headers=headers(attempt["token"])).status_code == 403
    assert api.post("/api/v2/team/icon", content=image(), headers=headers()).json()["url"] == "/api/v2/team/icon"
    first = api.get("/api/v2/team/icon")
    assert first.headers["content-type"] == "image/png"
    assert first.headers["cache-control"] == "public, max-age=300"
    assert api.get("/api/v2/team/icon", headers={"If-None-Match": first.headers["etag"]}).status_code == 304
    for kind in ("JPEG", "WEBP"):
        assert api.post("/api/v2/team/icon", content=image(kind, "blue"), headers=headers()).status_code == 200
    assert api.get("/api/v2/team/icon").headers["etag"] != first.headers["etag"]
    with api.app.state.store.read() as c:
        assert c.execute("SELECT count(*) FROM blobs WHERE name='team-icon.png'").fetchone()[0] == 1
    assert len([p for p in api.app.state.blobs.directory.rglob("*") if p.is_file()]) == 1


def test_icon_strips_metadata_makes_square_and_weak_etag_matches(api):
    from PIL.PngImagePlugin import PngInfo

    source = io.BytesIO()
    metadata = PngInfo()
    metadata.add_text("private", "acme internal")
    Image.new("RGB", (300, 100), "red").save(source, "PNG", pnginfo=metadata)
    assert api.post("/api/v2/team/icon", content=source.getvalue(), headers=headers()).status_code == 200
    response = api.get("/api/v2/team/icon")
    assert b"acme internal" not in response.content
    with Image.open(io.BytesIO(response.content)) as result:
        assert result.size == (300, 300) and not result.info
        assert result.getpixel((0, 0))[3] == 0
    assert (
        api.get("/api/v2/team/icon", headers={"If-None-Match": '"other", W/' + response.headers["etag"]}).status_code
        == 304
    )


def test_config_says_whether_an_icon_is_set_so_settings_never_asks_for_a_missing_one(api):
    assert api.get("/api/v2/config", headers=headers()).json()["team_icon"] == ""
    assert api.post("/api/v2/team/icon", content=image(), headers=headers()).status_code == 200
    digest = api.get("/api/v2/config", headers=headers("ben-test")).json()["team_icon"]
    assert digest and api.get("/api/v2/team/icon").headers["etag"] == f'"{digest}"'


def test_icon_storage_io_runs_outside_writer_gate_and_handles_failures(api, monkeypatch):
    """S3/disk put and delete happen outside SQLite's WriterGate; failed uploads never mutate DB and
    failed DB commits clean up orphaned uploads."""
    from backend.store import Problem

    store = api.app.state.store
    storage = api.app.state.blobs
    events = []

    class FakeS3:
        def __init__(self):
            self.fail_delete = False
            self.objects = {}
            self.deleted = []

        def head_object(self, **kwargs):
            from botocore.exceptions import ClientError

            key = kwargs["Key"]
            if key not in self.objects:
                raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
            return {"ContentLength": len(self.objects[key]), "Metadata": {}}

        def put_object(self, **kwargs):
            self.objects[kwargs["Key"]] = kwargs["Body"]
            return {}

        def get_object(self, **kwargs):
            return {"Body": io.BytesIO(self.objects[kwargs["Key"]])}

        def delete_object(self, **kwargs):
            assert not store.writer.queue, "s3.delete_object must not run while holding SQLite WriterGate"
            events.append(("delete", kwargs["Key"]))
            if self.fail_delete:
                raise RuntimeError("s3 delete unavailable")
            self.objects.pop(kwargs["Key"], None)
            self.deleted.append(kwargs["Key"])

    fake_s3 = FakeS3()
    real_put = storage.put

    def checked_put(data, content_type="application/octet-stream"):
        assert not store.writer.queue, "storage.put must not run while holding SQLite WriterGate"
        events.append(("put", len(data)))
        return real_put(data, content_type)

    monkeypatch.setattr(storage, "put", checked_put)
    monkeypatch.setattr(storage, "bucket", "test-bucket")
    monkeypatch.setattr(storage.settings, "blob_bucket", "test-bucket")
    monkeypatch.setattr(storage, "_s3", fake_s3)
    monkeypatch.setattr(storage._sources, "selected", "server")

    # First upload + replacement both run put and delete outside WriterGate.
    assert api.post("/api/v2/team/icon", content=image("PNG", "red"), headers=headers()).status_code == 200
    assert api.post("/api/v2/team/icon", content=image("PNG", "blue"), headers=headers()).status_code == 200
    assert [kind for kind, _ in events] == ["put", "put", "delete"]
    assert len(fake_s3.deleted) == 1

    # Failed post-commit cleanup returns 503 and preserves retired_digest; retry finishes cleanup once S3 recovers.
    fake_s3.fail_delete = True
    failed = api.post("/api/v2/team/icon", content=image("PNG", "green"), headers=headers())
    assert failed.status_code == 503
    # Subsequent upload is refused before mutating DB while cleanup still fails.
    still_failing = api.post("/api/v2/team/icon", content=image("PNG", "yellow"), headers=headers())
    assert still_failing.status_code == 503
    fake_s3.fail_delete = False
    assert api.post("/api/v2/team/icon", content=image("PNG", "yellow"), headers=headers()).status_code == 200

    # Idempotency replay returns the cached receipt without calling storage.put (even during a storage outage!).
    replay_key = "team-icon-replay-key-1"
    yellow = image("PNG", "yellow")
    assert api.post("/api/v2/team/icon", content=yellow, headers=headers(key=replay_key)).status_code == 200
    put_count_before = sum(1 for kind, _ in events if kind == "put")
    monkeypatch.setattr(storage, "put", lambda *a, **kw: (_ for _ in ()).throw(Problem("blob_storage", "outage", 503)))
    assert api.post("/api/v2/team/icon", content=yellow, headers=headers(key=replay_key)).status_code == 200
    assert sum(1 for kind, _ in events if kind == "put") == put_count_before
    monkeypatch.setattr(storage, "put", checked_put)

    # Concurrent upload touching the retired digest defers deletion to blob_purges instead of deleting live bytes!
    yellow_digest = api.get("/api/v2/config", headers=headers()).json()["team_icon"]
    storage.touch(yellow_digest)  # simulates a concurrent files.py upload of the same content-addressed digest
    yellow_key = storage.s3_key(yellow_digest)
    assert api.post("/api/v2/team/icon", content=image("PNG", "orange"), headers=headers()).status_code == 200
    assert yellow_key in fake_s3.objects, "concurrently touched digest must not be deleted eagerly"
    with store.read() as c:
        assert c.execute("SELECT 1 FROM blob_purges WHERE digest=?", (yellow_digest,)).fetchone() is not None

    # If DB mutation fails after upload succeeds, the newly uploaded blob is queued for GC rather than eagerly deleted.
    before_resp = api.get("/api/v2/team/icon")
    assert before_resp.status_code == 200, before_resp.text
    before_etag = before_resp.headers["etag"]

    def failing_mutate(*args, **kwargs):
        raise Problem("db_busy", "Simulated DB failure", 503, True)

    monkeypatch.setattr(store, "mutate", failing_mutate)
    resp = api.post("/api/v2/team/icon", content=image("PNG", "purple"), headers=headers())
    assert resp.status_code == 503
    assert api.get("/api/v2/team/icon").headers["etag"] == before_etag
    with store.read() as c:
        assert c.execute("SELECT count(*) FROM blob_purges").fetchone()[0] >= 2
