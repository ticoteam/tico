"""FV-16 visuals: GET /visuals/<token> makes the read checks the file's own download makes (files.version_refusal), on
the owner and access list as stored now, refuses an archived page, and checks the reader again in the read that fills
a live page. A cached Needs you is dropped the moment a teammate's access narrows (needs_share.MARK_SQL)."""

import json

import pytest

from backend import needs_share
from backend import visuals as V
from backend.auth import Identity
from backend.blobs import register
from backend.modules.channels.mail import postal_mail
from backend.tests.helpers.api import headers, post, restrict
from backend.tests.helpers.files import turn
from backend.tests.helpers.visuals import PNG

VISUALS = "http://visuals.localhost:9001"
ON_VISUALS = {"host": "visuals.localhost:9001"}
LIVE = b'<html><body><h1>Asks</h1><tico-tasks waiting-on="viewer" limit="5"></tico-tasks></body></html>'


@pytest.fixture(autouse=True)
def full(api, monkeypatch):
    """Pages are served here in full on the visual address, with no hosted copy to send the reader to."""
    from backend import tico_storage

    monkeypatch.setattr(api.app.state.store.settings, "visual_origin", VISUALS)
    monkeypatch.setattr(tico_storage, "visual_link", lambda *args, **kwargs: None)


def page(api, attempt, task, name="asks.html", data=LIVE):
    made = api.post(
        "/api/v2/pages",
        params={"name": name, "task": task},
        content=data,
        headers={**headers(attempt["token"]), "Content-Type": "text/html"},
    )
    assert made.status_code == 200, made.text
    return made.json()["page"]["file_id"]


def view(api, fid, who, version=1):
    token = V.mint(V.key_for(api.app, api.app.state.store.settings), "human:" + who, fid, version)
    return api.get("/visuals/" + token, headers=ON_VISUALS, follow_redirects=False)


def shared_page(api, data=LIVE):
    _, attempt = turn(api)
    task = post(api, "tasks", {"owner": "ops", "title": "Weekly review", "body": "x", "private": False}, "ben-test")
    return task["id"], page(api, attempt, task["id"], data=data)


def test_a_visual_is_refused_when_the_downloads_check_refuses_its_version(api, monkeypatch):
    """A postal scan's grant (files.version_refusal's mail fence) refuses the bytes on the download; the visual route
    refuses them too."""
    _, fid = shared_page(api, b"<p>plain page</p>")
    assert view(api, fid, "cara").status_code == 200
    monkeypatch.setattr(postal_mail, "scan_access", lambda *a, **kw: False)
    assert api.get(f"/api/v2/files/{fid}/versions/1", headers=headers("cara-test")).status_code == 404
    assert view(api, fid, "cara").status_code == 404


def test_an_archived_page_is_refused_on_the_visual_route(api):
    _, fid = shared_page(api, b"<p>plain page</p>")
    assert view(api, fid, "cara").status_code == 200
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE pages SET archived=1 WHERE file_id=?", (fid,))
    assert view(api, fid, "cara").status_code == 404


def test_a_visual_is_refused_once_the_stored_access_list_takes_the_readers_admin_away(api):
    """The route has no sign-in, so nothing else adopts the stored owner and access list for it (auth.sync_access):
    once Ben is made a plain member in the database, with no request in between, he no longer reads as an Admin a file
    of the Finance bot that only Cara may read."""
    from backend import access as Access

    data = PNG
    with api.app.state.store.transaction() as c:
        digest = api.app.state.blobs.put(data, "image/png")
        item = register(c, Identity("bot:finance", "bot"), digest, len(data), "chart.png", "image/png")
        row, _, _ = api.app.state.files.add_version(
            c,
            bot="finance",
            actor="bot:finance",
            scope="bot",
            task=None,
            conversation=None,
            attempt="",
            identity="upload:chart",
            title="Chart",
            name="chart.png",
            mime="image/png",
            blob_id=item["id"],
            digest=digest,
            size=len(data),
        )
        restrict(c, "finance", people=["cara"])
    fid = row["id"]
    # A signed-in request adopts the access list as it stands (Ben an Admin), as one always has before a visual.
    assert api.get(f"/api/v2/files/{fid}/versions/1", headers=headers("ben-test")).status_code == 200
    assert view(api, fid, "ben").status_code == 200  # Ben reads it as an Admin
    with api.app.state.store.transaction() as c:
        stored = Access._load_json(c, Access.ACCESS) or {}
        admins = [e for e in Access.load_access(c, api.app.state.store.settings)["admins"] if e != "ben@acme.example"]
        Access._store(c, Access.ACCESS, {**stored, "admins": admins})
    assert view(api, fid, "ben").status_code == 404


def test_a_visual_is_refused_when_the_access_list_changes_between_adopting_it_and_the_read(api, monkeypatch):
    """Ben's admin is taken away after the route adopts the access list and before its snapshot begins: the snapshot
    reads the newer list, so the policy in force is not the one it reads, and nothing is served on the old one."""
    from backend import access as Access

    data = PNG
    with api.app.state.store.transaction() as c:
        digest = api.app.state.blobs.put(data, "image/png")
        item = register(c, Identity("bot:finance", "bot"), digest, len(data), "chart.png", "image/png")
        row, _, _ = api.app.state.files.add_version(
            c,
            bot="finance",
            actor="bot:finance",
            scope="bot",
            task=None,
            conversation=None,
            attempt="",
            identity="upload:chart",
            title="Chart",
            name="chart.png",
            mime="image/png",
            blob_id=item["id"],
            digest=digest,
            size=len(data),
        )
        restrict(c, "finance", people=["cara"])
    fid = row["id"]
    assert view(api, fid, "ben").status_code == 200  # Ben reads it as an Admin
    auth, adopt = api.app.state.auth, api.app.state.auth.sync_access

    def adopt_then_demote(c):
        adopt(c)
        monkeypatch.setattr(auth, "sync_access", adopt)  # once
        with api.app.state.store.transaction() as w:
            stored = Access._load_json(w, Access.ACCESS) or {}
            admins = [
                e for e in Access.load_access(w, api.app.state.store.settings)["admins"] if e != "ben@acme.example"
            ]
            Access._store(w, Access.ACCESS, {**stored, "admins": admins})

    monkeypatch.setattr(auth, "sync_access", adopt_then_demote)
    assert view(api, fid, "ben").status_code == 404
    assert view(api, fid, "ben").status_code == 404  # the next request adopts the list: still not an Admin


def test_access_taken_away_between_the_first_read_and_the_live_fill_is_honoured(api, monkeypatch):
    """The page is restricted (Cara no longer reads it) after the route's first read and before it fills the live
    tags in a read of its own: the second read checks Cara again and refuses."""
    tid, fid = shared_page(api)
    assert view(api, fid, "cara").status_code == 200
    real = V.has_live

    def revoked_meanwhile(text):
        with api.app.state.store.transaction() as c:
            c.execute("UPDATE tasks SET private=1, requester_id='human:ben' WHERE id=?", (tid,))
            c.execute("UPDATE pages SET audience=? WHERE file_id=?", (json.dumps({"people": ["ben"]}), fid))
        return real(text)

    monkeypatch.setattr(V, "has_live", revoked_meanwhile)
    filled = []
    monkeypatch.setattr(V, "fill_live", lambda text, c, who, *rest: filled.append(who) or text)
    assert view(api, fid, "cara").status_code == 404
    assert filled == []


# ---------------------------------------------------------------------------------------------- needs_share
@pytest.fixture
def fresh_needs():
    needs_share.clear()
    yield
    needs_share.clear()


def narrowed(api, change):
    """Builds of one viewer's list before and after `change` commits a teammate_accesses write."""
    built = []

    def build():
        built.append(1)
        return [{"n": len(built)}]

    def once():
        with api.app.state.store.read_transaction() as c:
            return needs_share.items(c, "viewer", "", build, build)

    once()
    once()
    assert len(built) == 1  # kept at the same mark
    with api.app.state.store.transaction() as c:
        change(c)
    once()
    return len(built)


def _row(c, access):
    c.execute(
        "INSERT INTO teammate_accesses (id,target_type,target_id,access,revision,updated_by,created_at,updated_at) "
        "VALUES ('ta1','human','cara',?,1,'human:ana','2026-11-01','2026-11-01')",
        (json.dumps(access),),
    )


def test_a_kept_needs_you_is_built_again_when_a_teammates_access_row_narrows(api, fresh_needs):
    with api.app.state.store.transaction() as c:
        _row(c, {"see": {"everyone": True}})

    def narrow(c):
        c.execute(
            "UPDATE teammate_accesses SET access=?,revision=revision+1 WHERE id='ta1'",
            (json.dumps({"see": {"people": ["ana"]}}),),
        )

    assert narrowed(api, narrow) == 2


def test_a_kept_needs_you_is_built_again_when_a_teammates_access_row_is_deleted(api, fresh_needs):
    with api.app.state.store.transaction() as c:
        _row(c, {"see": {"people": ["ana", "ben"]}})
        # A newer row stays, so the newest update time does not move: only the count and revisions see the delete.
        c.execute(
            "INSERT INTO teammate_accesses (id,target_type,target_id,access,revision,updated_by,created_at,updated_at) "
            "VALUES ('ta2','human','dan','{}',1,'human:ana','2026-11-20','2026-11-20')"
        )
    assert narrowed(api, lambda c: c.execute("DELETE FROM teammate_accesses WHERE id='ta1'")) == 2
