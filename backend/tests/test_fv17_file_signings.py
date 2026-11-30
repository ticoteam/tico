"""FV-17 bug 7, the server's half: an archived or deleted file is never signed, and a signing refused after its bytes
were stored queues those bytes for removal (file_library.drain), as a delete queues its own."""

import hashlib

from backend.tests.helpers.api import headers
from backend.tests.test_file_signings import SIGNED, sign, task_pdf


def test_an_archived_file_is_not_signed(api):
    _, fid = task_pdf(api)
    archived = api.patch(f"/api/v2/files/{fid}", json={"archived": True}, headers=headers())
    assert archived.status_code == 200, archived.text
    refused = sign(api, fid)
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "archived"
    with api.app.state.store.read() as c:
        assert c.execute("SELECT current_version FROM bot_files WHERE id=?", (fid,)).fetchone()[0] == 1
        assert not c.execute("SELECT 1 FROM file_signings WHERE file_id=?", (fid,)).fetchone()


def test_a_deleted_file_is_not_signed(api):
    _, fid = task_pdf(api)
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE bot_files SET state='deleted' WHERE id=?", (fid,))
    refused = sign(api, fid)
    assert refused.status_code == 404, refused.text
    with api.app.state.store.read() as c:
        assert not c.execute("SELECT 1 FROM file_signings WHERE file_id=?", (fid,)).fetchone()


def test_signed_bytes_stored_for_a_signing_refused_in_its_write_are_queued_for_removal(api, monkeypatch):
    """The file changes between the check before the bytes are stored and the write: the write refuses, and the bytes no
    row holds are queued for drain rather than kept forever."""
    _, fid = task_pdf(api)
    store, blobs = api.app.state.store, api.app.state.blobs
    put = blobs.put_staged

    def put_then_changed(*args, **kwargs):
        stored = put(*args, **kwargs)
        # someone saved a newer version meanwhile
        with store.transaction() as c:
            c.execute("UPDATE bot_files SET current_version=current_version+1 WHERE id=?", (fid,))
        return stored

    monkeypatch.setattr(blobs, "put_staged", put_then_changed)
    refused = sign(api, fid)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "stale_version", refused.text
    digest = hashlib.sha256(SIGNED).hexdigest()
    with store.read() as c:
        assert c.execute("SELECT 1 FROM blob_purges WHERE digest=?", (digest,)).fetchone()
        assert not c.execute("SELECT 1 FROM blobs WHERE digest=?", (digest,)).fetchone()


def test_a_signing_that_lands_queues_nothing(api):
    _, fid = task_pdf(api)
    assert sign(api, fid).status_code == 200
    with api.app.state.store.read() as c:
        digest = hashlib.sha256(SIGNED).hexdigest()
        assert not c.execute("SELECT 1 FROM blob_purges WHERE digest=?", (digest,)).fetchone()
