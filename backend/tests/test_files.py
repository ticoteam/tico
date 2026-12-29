"""Files: visibility first (a private chat leaks nothing), versions, refusals,
S3 imports and link rules. See docs/files.md."""

import base64
from contextlib import contextmanager
import os

import pytest

from backend import read_cache, task_privacy
from backend.entities import store as ES
from backend.store import H
from backend.tests.helpers.api import assign, claim, headers, post, ready, runner
from backend.tests.helpers.company import bot
from clients import bot_files as BF
from backend.tests.helpers.files import publish, turn


def listing(api, bot="ops", who="ben-test"):
    r = api.get(f"/api/v2/bots/{bot}/files", headers=headers(who))
    assert r.status_code == 200, r.text
    return r.json()


def test_a_private_chats_file_is_invisible_to_everyone_else(api):
    _, attempt = turn(api)
    made = publish(api, attempt)
    assert made.status_code == 200, made.text
    fid = made.json()["file"]["id"]
    assert listing(api)["total"] == 1
    for other in ("ana-test", "cara-test"):  # the company owner included: a personal chat is not theirs
        page = listing(api, who=other)
        assert page["total"] == 0 and page["files"] == []
        for path in ("", "/info", "/activity", "/versions", "/versions/1", "/meta"):
            assert api.get("/api/v2/files/" + fid + path, headers=headers(other)).status_code == 404, path
        assert "plan" not in api.get("/api/v2/bots/ops/files?limit=100", headers=headers(other)).text
    # Promote is the owner's or a bot administrator's, explicit and audited; then everyone who sees the bot sees it.
    assert api.patch("/api/v2/files/" + fid, json={"promote": True}, headers=headers("cara-test")).status_code == 404
    assert (
        api.patch("/api/v2/files/" + fid, json={"promote": True}, headers=headers(attempt["token"])).status_code == 403
    )
    assert api.patch("/api/v2/files/" + fid, json={"promote": True}, headers=headers("ben-test")).status_code == 200
    assert listing(api, who="cara-test")["total"] == 1
    assert api.get("/api/v2/files/" + fid, headers=headers("cara-test")).content == b"# Plan"
    log = api.get("/api/v2/files/" + fid + "/activity", headers=headers("cara-test")).json()["activity"]
    assert [a["action"] for a in log] == ["promoted", "created"]


def test_info_is_the_rail_row_of_a_file_the_viewer_sees(api):
    _, attempt = turn(api)
    fid = publish(api, attempt).json()["file"]["id"]
    got = api.get(f"/api/v2/files/{fid}/info", headers=headers("ben-test"))
    assert got.status_code == 200, got.text
    row = got.json()["file"]
    listed = next(f for f in listing(api)["files"] if f["id"] == fid)
    # Info is the rail row plus the details the list leaves out (file_details.details).
    assert {k: row[k] for k in listed} == listed
    assert {k: v for k, v in row.items() if k not in listed} == {
        "tags": [],
        "links": [],
        "metadata": {},
        "parent": None,
        "may_edit": True,
    }
    assert row["bot"] == "ops" and row["version"] == 1 and row["open"]["type"] == "tico"
    assert api.get("/api/v2/files/file-missing-000000000000/info", headers=headers("ben-test")).status_code == 404


def traced(api, request):
    """(the response, every SQL statement the request ran)."""
    from backend.tests.helpers.statement_scope import measuring, recorder

    store, statements = api.app.state.store, []
    take, give = store._take, store._give

    def tracing():
        c = take()
        c.set_trace_callback(recorder(statements))
        return c

    def untracing(c):
        c.set_trace_callback(None)
        give(c)

    store._take, store._give = tracing, untracing
    try:
        with measuring(statements):
            result = request()
        return result, statements
    finally:
        store._take, store._give = take, give


def test_a_files_page_reads_a_fixed_number_of_statements_and_counts_only_what_each_person_sees(api, monkeypatch):
    """The page decides every active file to count what the caller may see. Those checks read together, so a bot with
    many files costs what a bot with a few does, and each decision (and so the page and its total) is the one made
    file by file: a private task, a private parent blob, a private message or a deleted task still hides a file."""
    store, media = api.app.state.store, api.app.state.file_metadata
    media.stop.set()  # previews write in the background: count only the page's reads
    media.wake.set()
    _, attempt = turn(api)
    with store.transaction() as c:
        hidden = H.task_create(c, "human:ben", "Private launch", "Secret", "bot:ops", private=True, lint=False)
        msg = H.task_comment(c, "human:ben", hidden["id"], "Hush input", wake=False)["id"]

    def add(prefix, n):
        """n bot-wide files after one that stays in Ben's chat."""
        made = []
        for i in range(n + 1):
            r = publish(api, attempt, f"{prefix}-{i}.md", f"# {prefix} {i}")
            assert r.status_code == 200, r.text
            fid = r.json()["file"]["id"]
            if i:
                assert (
                    api.patch("/api/v2/files/" + fid, json={"promote": True}, headers=headers("ben-test")).status_code
                    == 200
                )
            made.append(fid)
        return made

    def blob(c, fid):
        return c.execute("SELECT blob_id FROM bot_file_versions WHERE file_id=?", (fid,)).fetchone()[0]

    tasked, attached, poster, posted, framed, messaged, trashed, scoped, thumbed = add("hush", 9)[1:]
    with store.transaction() as c:
        c.execute("UPDATE bot_files SET task_id=? WHERE id=?", (hidden["id"], tasked))
        # An archived file in the private task's scope keeps its blob and its version's thumbnail private.
        c.execute(
            "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,locator,first_activity_at,last_activity_at,"
            "archived) VALUES('holder','ops',?,'holder','Holder','document','holder','2026','2026',1)",
            ("task:" + hidden["id"],),
        )
        c.execute(
            "INSERT INTO bot_file_versions(file_id,version,blob_id,thumb_blob_id,digest,size,name,mime,actor,"
            "created_at) VALUES('holder',1,?,?,'d',1,'holder.md','text/markdown','bot:ops','2026')",
            (blob(c, scoped), blob(c, thumbed)),
        )
        c.execute(
            "INSERT INTO blob_media(blob_id,thumb_blob_id,media_state) VALUES(?,?,'ready')",
            (blob(c, tasked), blob(c, framed)),
        )
        c.execute("INSERT INTO task_assets(task_id,blob_id) VALUES(?,?)", (hidden["id"], blob(c, attached)))
        c.execute("INSERT INTO task_assets(task_id,blob_id) VALUES(?,?)", (hidden["id"], blob(c, poster)))
        c.execute(
            "INSERT INTO blob_media(blob_id,poster_blob_id,media_state) VALUES(?,?,'ready')",
            (blob(c, poster), blob(c, posted)),
        )
        c.execute("INSERT INTO message_assets(message_id,blob_id) VALUES(?,?)", (msg, blob(c, messaged)))
        c.execute("INSERT INTO task_trash_assets(task_id,blob_id) VALUES('gone',?)", (blob(c, trashed),))
    viewers = ("ben-test", "cara-test", "ana-test", attempt["token"])

    def pages(limit=5):
        """Each viewer's first page and its statements, read once before: a run's and a message's provenance is kept
        between requests (provenance_clock), whatever the number of files."""
        out = {}
        for who in viewers:

            def page():
                return api.get(f"/api/v2/bots/ops/files?limit={limit}", headers=headers(who))

            page()
            out[who] = traced(api, page)
        return out

    add("public", 9)
    few = pages()
    add("more", 29)
    many = pages()
    for who in viewers:
        assert few[who][0].status_code == many[who][0].status_code == 200, many[who][0].text
        assert len(many[who][0].json()["files"]) == 5, who
        assert many[who][0].json()["total"] - few[who][0].json()["total"] == (
            30 if who in ("ben-test", attempt["token"]) else 29
        ), who
        assert len(many[who][1]) == len(few[who][1]) < 60, (who, len(few[who][1]), len(many[who][1]))

    whole = {who: response.json() for who, (response, _) in pages(100).items()}
    assert whole["cara-test"]["total"] == len(whole["cara-test"]["files"]) == 9 + 29
    assert "hush" not in api.get("/api/v2/bots/ops/files?limit=100", headers=headers("cara-test")).text
    assert {tasked, attached, poster, posted, framed, messaged, scoped, thumbed} <= {
        f["id"] for f in whole["ben-test"]["files"]
    }
    assert trashed not in {f["id"] for page in whole.values() for f in page["files"]}
    # Batches split at every other file decide the same: no blob's links are lost or crossed between batches.
    chunks = H.chunks
    monkeypatch.setattr(H, "chunks", lambda values, size=500: chunks(values, 2))
    for who, response in whole.items():
        assert api.get("/api/v2/bots/ops/files?limit=100", headers=headers(who)).json() == response, who
    # The same pages, every file decided alone with nothing read ahead, as before the reads were batched.
    monkeypatch.setattr(read_cache, "cache", lambda c: None)
    for who, response in whole.items():
        again = api.get("/api/v2/bots/ops/files?limit=100", headers=headers(who)).json()
        assert again == response, who
        assert again["total"] == len(again["files"]), who


def _media(api, attempt, names, task, kind="image", start=0):
    """Published files made pictures (or videos) on `task`, each newer than the last: {name: id}."""
    store, made = api.app.state.store, {}
    for i, name in enumerate(names, start):
        r = publish(api, attempt, f"{name}.md", f"# {name}")
        assert r.status_code == 200, r.text
        made[name] = r.json()["file"]["id"]
        assert (
            api.patch("/api/v2/files/" + made[name], json={"promote": True}, headers=headers("ben-test")).status_code
            == 200
        )
        with store.transaction() as c:
            c.execute(
                "UPDATE bot_files SET kind=?,task_id=?,last_activity_at=? WHERE id=?",
                (kind, task, f"2030-01-01T00:{i // 60:02d}:{i % 60:02d}Z", made[name]),
            )
    return made


def _made(api, who, limit=6):
    r = api.get(f"/api/v2/bots/ops/files?media=1&limit={limit}", headers=headers(who))
    assert r.status_code == 200, r.text
    return r.json()


def test_made_recently_is_its_stored_pictures_and_videos_of_tasks_the_reader_may_read(api):
    """The agent page's Made recently (`media=1`): only a bot's stored images and videos on a task, newest first,
    through the same checks as its whole list, so a private task's video stays hidden from someone who can't read the
    task. A page, a linked Google Drawing, a picture whose bytes never arrived and a bot-wide picture with no task are
    not previews."""
    store = api.app.state.store
    _, attempt = turn(api)
    with store.transaction() as c:
        open_ = H.task_create(c, "human:ben", "Launch", "Plan it", "bot:ops", lint=False)["id"]
        hidden = H.task_create(c, "human:ben", "Private launch", "Secret", "bot:ops", private=True, lint=False)["id"]
    made = _media(api, attempt, ["notes"], open_, kind="document")
    made |= _media(api, attempt, ["still", "drawing", "unsynced", "loose"], open_, start=1)
    made |= _media(api, attempt, ["hush-cut"], hidden, kind="video", start=5)
    made |= _media(api, attempt, ["cut"], open_, kind="video", start=6)
    with store.transaction() as c:
        c.execute("UPDATE bot_files SET locator='remote_link' WHERE id=?", (made["drawing"],))
        c.execute("UPDATE bot_files SET state='not_synced',current_version=0 WHERE id=?", (made["unsynced"],))
        c.execute("UPDATE bot_files SET task_id=NULL WHERE id=?", (made["loose"],))

    ben = _made(api, "ben-test")
    assert [f["id"] for f in ben["files"]] == [made["cut"], made["hush-cut"], made["still"]], ben
    assert ben["total"] is None and ben["has_more"] is False
    assert all("poster_blob_id" in f and f["task_id"] for f in ben["files"])
    cara = _made(api, "cara-test")
    assert [f["id"] for f in cara["files"]] == [made["cut"], made["still"]]
    # The whole list still has every file the reader sees; only Made recently leaves the rest out.
    assert {made["notes"], made["loose"]} <= {f["id"] for f in listing(api, who="cara-test")["files"]}


def test_made_recently_reads_newest_first_and_stops_once_it_has_enough(api, monkeypatch):
    """Made recently reads the bot's media newest first and stops at `limit`: a bot with forty more pictures costs the
    same statements, it decides only the files it shows, and none is counted."""
    from backend import files as F

    store = api.app.state.store
    api.app.state.file_metadata.stop.set()  # previews write in the background: count only the read's statements
    api.app.state.file_metadata.wake.set()
    _, attempt = turn(api)
    with store.transaction() as c:
        task = H.task_create(c, "human:ben", "Launch", "Plan it", "bot:ops", lint=False)["id"]

    def read():
        return api.get("/api/v2/bots/ops/files?media=1&limit=3", headers=headers("ben-test"))

    _media(api, attempt, [f"few-{i}" for i in range(4)], task)
    read()
    few = traced(api, read)
    newest = _media(api, attempt, [f"many-{i}" for i in range(40)], task, start=4)
    read()
    decided, decide = [], F.file_visible
    monkeypatch.setattr(
        F,
        "file_visible",
        lambda c, auth, who, row, cache: decided.append(row["id"]) or decide(c, auth, who, row, cache),
    )
    many = traced(api, read)
    assert len(decided) == 3, len(decided)
    assert [f["id"] for f in many[0].json()["files"]] == [newest[f"many-{i}"] for i in (39, 38, 37)]
    assert many[0].json()["has_more"] is False and many[0].json()["total"] is None
    assert len(many[1]) == len(few[1]), (len(few[1]), len(many[1]))


def test_made_recently_stops_at_its_sixth_readable_file_before_the_private_ones_under_it(api, monkeypatch):
    """Six pictures the reader may see, then thirty on a private task they may not: Made recently stops at the sixth,
    deciding none of the private ones (no look ahead for a seventh, which would read every one of them)."""
    from backend import files as F

    store = api.app.state.store
    api.app.state.file_metadata.stop.set()  # previews write in the background: count only the read's statements
    api.app.state.file_metadata.wake.set()
    _, attempt = turn(api)
    with store.transaction() as c:
        open_ = H.task_create(c, "human:ben", "Launch", "Plan it", "bot:ops", lint=False)["id"]
        hidden = H.task_create(c, "human:ben", "Private launch", "Secret", "bot:ops", private=True, lint=False)["id"]
    _media(api, attempt, [f"hush-{i}" for i in range(30)], hidden)
    shown = _media(api, attempt, [f"seen-{i}" for i in range(6)], open_, start=30)
    decided, decide = [], F.file_visible
    monkeypatch.setattr(
        F,
        "file_visible",
        lambda c, auth, who, row, cache: decided.append(row["id"]) or decide(c, auth, who, row, cache),
    )
    cara = _made(api, "cara-test")
    assert [f["id"] for f in cara["files"]] == [shown[f"seen-{i}"] for i in range(5, -1, -1)], cara
    assert cara["has_more"] is False and cara["total"] is None
    assert decided == [shown[f"seen-{i}"] for i in range(5, -1, -1)], len(decided)


def test_made_recently_checks_at_most_its_newest_few_and_shows_fewer_past_them(api, monkeypatch):
    """A bot's newest pictures all on a task the reader may not read, the ones they may see older: Made recently checks
    only the newest MEDIA_SCAN and shows what it found among them (here none), never every file the bot made."""
    from backend import files as F

    store = api.app.state.store
    _, attempt = turn(api)
    with store.transaction() as c:
        open_ = H.task_create(c, "human:ben", "Launch", "Plan it", "bot:ops", lint=False)["id"]
        hidden = H.task_create(c, "human:ben", "Private launch", "Secret", "bot:ops", private=True, lint=False)["id"]
    seen = _media(api, attempt, [f"seen-{i}" for i in range(2)], open_)
    _media(api, attempt, [f"hush-{i}" for i in range(12)], hidden, start=2)
    monkeypatch.setattr(F, "MEDIA_SCAN", 10)
    decided, decide = [], F.file_visible
    monkeypatch.setattr(
        F,
        "file_visible",
        lambda c, auth, who, row, cache: decided.append(row["id"]) or decide(c, auth, who, row, cache),
    )
    assert _made(api, "cara-test")["files"] == []
    assert len(decided) == 10, len(decided)
    monkeypatch.setattr(F, "MEDIA_SCAN", 14)
    assert [f["id"] for f in _made(api, "cara-test")["files"]] == [seen["seen-1"], seen["seen-0"]]


def test_made_recently_reads_its_rows_and_their_activity_in_one_snapshot(api, monkeypatch):
    """A file someone acts on while Made recently checks it shows as it was when the check began: the rows it checks
    and the versions and last activity it shows them with are one snapshot, never a row of one moment beside the
    activity of the next. Its one readable picture sits past fifty private ones, in the last chunk of the scan, which
    ends the candidates' read before its activity is read."""
    from backend import files as F

    store = api.app.state.store
    _, attempt = turn(api)
    with store.transaction() as c:
        open_ = H.task_create(c, "human:ben", "Launch", "Plan it", "bot:ops", lint=False)["id"]
        hidden = H.task_create(c, "human:ben", "Private launch", "Secret", "bot:ops", private=True, lint=False)["id"]
    made = _media(api, attempt, ["still"], open_)
    _media(api, attempt, [f"hush-{i}" for i in range(50)], hidden, start=1)
    before = [(f["id"], f["actor"], f["action"]) for f in _made(api, "cara-test")["files"]]
    assert [x[0] for x in before] == [made["still"]] and before[0][2] != "renamed", before
    acted, decide = [], F.file_visible

    def act_then_decide(c, auth, who, row, cache):
        if row["id"] == made["still"] and not acted:  # another request acts on it while this one reads
            with store.transaction() as w:
                w.execute(
                    "INSERT INTO bot_file_activity(file_id,actor,action,created_at) VALUES (?,?,?,?)",
                    (made["still"], "human:cara", "renamed", "2031-01-01T00:00:00Z"),
                )
            acted.append(row["id"])
        return decide(c, auth, who, row, cache)

    # SQLite may hold a plain read's statements open across the scan, so the race does not always show without the
    # snapshot: the read is also seen to run in one (store.read_transaction).
    snapshots, real = [], store.read_transaction

    @contextmanager
    def snapshot():
        with real() as c:
            snapshots.append(c)
            yield c

    monkeypatch.setattr(F, "file_visible", act_then_decide)
    monkeypatch.setattr(store, "read_transaction", snapshot)
    files = _made(api, "cara-test")["files"]
    assert acted == [made["still"]]
    assert [(f["id"], f["actor"], f["action"]) for f in files] == before, files
    assert snapshots, "Made recently read outside one snapshot"


def test_refusals_and_a_bot_writes_only_its_own_files(api):
    machine, attempt = turn(api, "ops")
    for name in (".env", "prod-credentials.csv", "id_rsa.txt", "tool.exe", "setup.sh"):
        assert publish(api, attempt, name).status_code == 422, name
    assert publish(api, attempt, "x.md", path="../x.md").status_code == 422
    r = publish(api, attempt, "tool", "\x7fELF\x02\x01\x01\x00" + "\x00" * 8)  # an ELF header
    assert r.status_code == 422 and "is a program" in r.text, r.text
    big = api.post(
        "/api/v2/files/uploads?name=big.csv",
        content=b"x" * (BF.MAX_BYTES + 1),
        headers={**headers(attempt["token"]), "Content-Type": "application/octet-stream"},
    )
    assert big.status_code == 422, big.text
    assert listing(api)["total"] == 0
    # A bot cannot pick another bot's page: the authenticated identity decides.
    assign(api, machine, "finance")
    ready(api, machine, ["ops", "finance"])
    mine = publish(api, attempt, "mine.md", bot="finance", scope="bot")
    assert mine.status_code == 403  # inside a chat: not bot-wide
    mine = publish(api, attempt, "mine.md", bot="finance").json()["file"]
    assert listing(api, "finance", "ana-test")["total"] == 0
    post(api, "chat/finance", {"text": "hello"}, "ana-test")
    other = claim(api, machine, "finance")
    assert (
        api.patch("/api/v2/files/" + mine["id"], json={"title": "stolen"}, headers=headers(other["token"])).status_code
        == 404
    )
    assert (
        api.post("/api/v2/files/uploads", json={"name": "a.md", "text": "a"}, headers=headers("ana-test")).status_code
        == 403
    )


def test_an_agent_attaches_any_work_file_a_person_can_but_never_a_program(api):
    """An agent's task attachments take people's rule (clients/bot_files.py), as JSON and as a form: captions, hidden
    and extensionless work files go alongside common documents and images with credential-related names.
    Recognized credential files and programs are refused.
    A person's upload is unchanged: no type check at all."""
    from backend.tests.helpers.pins import task

    tid = task(api, "bot:ops", "Caption the launch video")
    _, attempt = turn(api)
    captions = b"1\n00:00:01,000 --> 00:00:03,000\nHello\n"
    elf = b"\x7fELF\x02\x01\x01\x00" + bytes(8)  # the first 16 bytes of a 64-bit little-endian ELF

    def attach(token, name, data, form=False):
        path = f"/api/v2/tasks/{tid}/files"
        if form:
            return api.post(path, files={"file": (name, data)}, headers=headers(token))
        body = {"name": name, "content_base64": base64.b64encode(data).decode()}
        return api.post(path, json=body, headers=headers(token))

    for form in (False, True):
        for name, data in (
            ("launch.srt", captions),
            ("Makefile", b"all:\n"),
            (".gitignore", b"*.log\n"),
            ("raw.bin", b"\x00\x01"),
            ("fit.py", b"#!/usr/bin/env python3\n"),
            ("cities.csv", b"MZ,Maputo\n"),
            ("env-setup.md", b"# Setup guide"),
            ("credentials-flow.html", b"<p>Sign-in flow</p>"),
            ("credentials guide.pdf", b"%PDF-1.4"),
            ("credentials-screen.png", b"\x89PNG\r\n\x1a\n"),
        ):
            made = attach(attempt["token"], name, data, form)
            assert made.status_code == 200, (form, name, made.text)
        for name, data in (
            ("tool.exe", b"MZ\x90\x00"),
            ("tool", elf),
            ("run", b"#!/bin/sh\n"),
            ("run.", b"#!/bin/sh\n"),
            *(
                (name, b"example")
                for name in (
                    ".env",
                    ".env.local.txt",
                    "cert.pem",
                    "signing.key",
                    "id_rsa",
                    ".netrc",
                    "credentials.yaml",
                    ".credentials.txt",
                )
            ),
        ):
            refused = attach(attempt["token"], name, data, form)
            assert refused.status_code == 422 and "never published" in refused.text, (form, name, refused.text)
    srt = next(
        f for f in api.get(f"/api/v2/tasks/{tid}/files", headers=headers()).json()["files"] if f["name"] == "launch.srt"
    )
    assert api.get("/api/v2/files/" + srt["id"], headers=headers()).content == captions
    for name, data in (("tool", elf), ("credentials.yaml", b"%PDF-1.4")):
        assert attach("ana-test", name, data, form=True).status_code == 200, name


def test_a_file_that_failed_to_sync_is_ready_again_once_it_publishes(api):
    """bot_files.state (docs/status-and-state.md#bot_filesstate): the runner's `sync=failed` report marks a file
    not_synced, and the next successful publish of the same file makes it ready again, changed bytes or not."""
    _, attempt = turn(api)

    def state(fid):
        with api.app.state.store.read() as c:
            return c.execute("SELECT state FROM bot_files WHERE id=?", (fid,)).fetchone()[0]

    failed = publish(api, attempt, sync="failed")
    assert failed.status_code == 200, failed.text
    fid = failed.json()["file"]["id"]
    assert failed.json()["synced"] is False and state(fid) == "not_synced"
    made = publish(api, attempt)
    assert made.json()["file"]["id"] == fid and state(fid) == "ready"
    # A file that was ready can fail a later sync, and the same bytes published again recover it.
    assert publish(api, attempt, sync="failed").status_code == 200 and state(fid) == "not_synced"
    again = publish(api, attempt)
    assert again.json()["changed"] is False and state(fid) == "ready"


def test_local_rules_refuse_traversal_links_env_and_oversize(tmp_path):
    root = tmp_path / "checkout"
    (root / "reports").mkdir(parents=True)
    (root / "reports" / "ok.md").write_text("fine")
    (root / "reports" / ".env").write_text("KEY=1")
    (tmp_path / "outside.md").write_text("secret")
    os.symlink(tmp_path / "outside.md", root / "reports" / "link.md")
    with open(root / "reports" / "huge.csv", "wb") as stream:
        stream.truncate(BF.MAX_BYTES + 1)
    os.link(root / "reports" / "ok.md", root / "reports" / "copy.md")
    assert BF.read_local(root, "reports/copy.md")[2] == b"fine"
    for bad in (
        "../outside.md",
        str(tmp_path / "outside.md"),
        "reports/../../outside.md",
        "reports/link.md",
        "reports/.env",
        "reports/huge.csv",
        "reports",
    ):
        with pytest.raises(BF.Refused):
            BF.local_file(root, bad)


# FV-17 bug 1: a file kept on a private task stays on that task. Its scope, not only its task column, says so: an
# edit keeps it there, it does not become bot-wide, and it is not an entity's shared memory page.
BEN = "ben-test"  # a bot administrator, party to the private task


def private_task(api, title="Private plan"):
    return post(api, "tasks", {"owner": "ops", "title": title, "body": "Work", "private": True}, "ben-test")["id"]


def public_task(api):
    return post(api, "tasks", {"owner": "ops", "title": "Open plan", "body": "Work"}, "ben-test")["id"]


def publish_page(api, token, task, name="plan.html"):
    r = api.post("/api/v2/pages", json={"name": name, "text": "<p>Plan</p>", "task": task}, headers=headers(token))
    assert r.status_code == 200, r.text
    return r.json()["page"]["file_id"]


def edit(api, fid, body):
    return api.patch(f"/api/v2/files/{fid}", json=body, headers=headers(BEN))


def stored(api, fid):
    with api.app.state.store.read() as c:
        return dict(c.execute("SELECT task_id, scope FROM bot_files WHERE id=?", (fid,)).fetchone())


def test_a_file_scoped_to_a_private_task_keeps_its_task_and_scope_on_edit(api):
    ops = bot(api, "ops")
    task, other = private_task(api), public_task(api)
    fid = publish_page(api, ops, task)
    for body in ({"task": ""}, {"task": other}, {"promote": True}, {"task": "", "promote": True}):
        refused = edit(api, fid, body)
        assert refused.status_code == 403 and refused.json()["error"]["code"] == "privacy", (body, refused.text)
    assert stored(api, fid) == {"task_id": task, "scope": "task:" + task}
    assert edit(api, fid, {"title": "Renamed plan"}).status_code == 200  # other edits still work


def test_a_file_whose_scope_names_a_private_task_stays_there_even_without_its_task_column(api):
    ops = bot(api, "ops")
    task = private_task(api)
    fid = publish_page(api, ops, task)
    with api.app.state.store.transaction() as c:  # a row written before the task column was kept with the scope
        c.execute("UPDATE bot_files SET task_id=NULL WHERE id=?", (fid,))
    refused = edit(api, fid, {"promote": True})
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "privacy", refused.text
    assert stored(api, fid)["scope"] == "task:" + task
    with api.app.state.store.transaction() as c:
        acme = ES.upsert(c, "human:ana", "organization", match={"domain": "acme.example"}, name="Acme")["id"]
    linked = api.post(
        f"/api/v2/pages/{fid}/links", json={"target": f"entity:{acme}", "role": "memory"}, headers=headers(BEN)
    )
    assert linked.status_code == 422 and "company-wide" in linked.text, linked.text


def test_a_file_moving_to_a_private_task_is_not_made_bot_wide_in_the_same_edit(api):
    ops = bot(api, "ops")
    task, other = private_task(api), public_task(api)
    fid = publish_page(api, ops, other)
    refused = edit(api, fid, {"task": task, "promote": True})
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "privacy", refused.text
    assert stored(api, fid) == {"task_id": other, "scope": "task:" + other}


def test_a_file_written_in_a_private_task_run_is_not_made_bot_wide(api):
    bot(api, "ops")
    machine = runner(api)
    assign(api, machine, "ops")
    ready(api, machine, ["ops"])
    task = private_task(api)
    other = public_task(api)
    attempt = claim(api, machine, "ops")
    with api.app.state.store.read() as c:
        assert task in task_privacy.attempt_tasks(c, attempt["id"])
    fid = publish_page(api, attempt["token"], other)  # kept on the open task, written by the private task's run
    with api.app.state.store.read() as c:
        assert c.execute("SELECT attempt_id FROM bot_file_versions WHERE file_id=?", (fid,)).fetchone()[0]
    refused = edit(api, fid, {"promote": True})
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "privacy", refused.text
    assert stored(api, fid)["scope"] == "task:" + other
    with api.app.state.store.transaction() as c:
        acme = ES.upsert(c, "human:ana", "organization", match={"domain": "acme.example"}, name="Acme")["id"]
    linked = api.post(
        f"/api/v2/pages/{fid}/links", json={"target": f"entity:{acme}", "role": "memory"}, headers=headers(BEN)
    )
    assert linked.status_code == 422 and "company-wide" in linked.text, linked.text


def test_a_file_on_an_open_task_is_still_made_bot_wide(api):
    ops = bot(api, "ops")
    fid = publish_page(api, ops, public_task(api))
    promoted = edit(api, fid, {"promote": True})
    assert promoted.status_code == 200, promoted.text
    assert stored(api, fid)["scope"] == "bot"


def test_listed_files_batch_private_meeting_tasks_and_reentrant_page_origins(api):
    from backend.auth import Identity
    from backend.store import encode

    store = api.app.state.store
    store.settings.test_identities["direct"] = Identity(
        "human:ana", "owner", "ana@acme.example", via_proxy=True, direct_human=True
    )
    _, attempt = turn(api)
    with store.transaction() as c:
        tasks = [
            H.task_create(c, "human:ben", f"Follow up {i}", "Notes", "human:ben", private=True, lint=False)["id"]
            for i in range(3)
        ]
        c.execute(
            "INSERT INTO live_meetings(id,owner_actor,title,state,visibility,window_ms,created_at,updated_at,started_at) "
            "VALUES('sync','human:ben','Sync','ended','private',15000,'now','now','now')"
        )
        c.execute("INSERT INTO live_meeting_access VALUES('sync','human:ana','human:ben','now')")
        c.executemany("UPDATE tasks SET live_meeting_id='sync' WHERE id=?", [(tid,) for tid in tasks])
        # The run's input names an archived page that uses the same run and blob as a listed file.
        c.execute(
            "UPDATE messages SET refs=? WHERE id=(SELECT message_id FROM jobs WHERE id=?)",
            (encode({"live_meetings": ["sync"], "page": "file-" + "a" * 24}), attempt["job_id"]),
        )

    def add(start, end):
        with store.transaction() as c:
            for i in range(start, end):
                bid, digest = f"asset-{i}", f"{i:064x}"
                c.execute(
                    "INSERT INTO blobs(id,digest,name,content_type,size,owner,created_at) "
                    "VALUES(?,?,'note.md','text/plain',1,'bot:ops','now')",
                    (bid, digest),
                )
                c.execute("INSERT INTO task_assets VALUES(?,?)", (tasks[i % len(tasks)], bid))
                for archived in range(2 if i == 0 else 1):
                    fid = "file-" + ("a" * 24 if archived else f"{i:024d}")
                    c.execute(
                        "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,locator,current_version,"
                        "first_activity_at,last_activity_at,archived) "
                        "VALUES(?,'ops','bot',?,'Notes','document','tico_blob',1,'now','now',?)",
                        (fid, fid, archived),
                    )
                    c.execute(
                        "INSERT INTO bot_file_versions(file_id,version,blob_id,digest,size,name,mime,attempt_id,"
                        "actor,created_at) VALUES(?,1,?,?,1,'note.md','text/plain',?,'bot:ops','now')",
                        (fid, bid, digest, attempt["id"]),
                    )
                    c.execute(
                        "INSERT INTO pages(file_id,own_permissions,audience,created_at,updated_at) "
                        "VALUES(?,?,?,'now','now')",
                        (fid, 1 - archived, None if archived else encode({"everyone": False})),
                    )

    def measure(n):
        response, sql = traced(api, lambda: api.get("/api/v2/bots/ops/files?limit=5", headers=headers("direct")))
        assert response.status_code == 200, response.text
        assert response.json()["total"] == n, response.text
        batches = sum("FROM blob_media WHERE poster_blob_id IN" in s for s in sql)
        print(f"{n} Listed files: {len(sql)} statements, {batches} blob batches")
        return len(sql), batches

    add(0, 6)
    few = measure(6)
    add(6, 60)
    many = measure(60)
    assert many[0] <= few[0] + 2 and many[0] < 120, (few, many)
    assert many[1] == few[1] == 1
    assert listing(api, who="ben-test")["total"] == 60
    assert listing(api, who="cara-test")["total"] == 0
    with store.transaction() as c:
        c.execute("DELETE FROM live_meeting_access WHERE meeting_id='sync'")
    assert listing(api, who="direct")["total"] == 0


def test_uncounted_continuation_seeks_past_ties_and_stops_after_one_visible_lookahead(api, monkeypatch):
    from backend import files

    with api.app.state.store.transaction() as c:
        for i in range(120):
            fid = f"note-{i:03d}"
            c.execute(
                "INSERT INTO bot_files(id,bot_id,scope,identity,title,kind,locator,first_activity_at,last_activity_at) "
                "VALUES(?,'ops',?,?,'Notes','document','tico_blob','now','now')",
                (fid, "task:missing" if 60 <= i < 115 else "bot", fid),
            )

    def page(**params):
        r = api.get(
            "/api/v2/bots/ops/files",
            params={"q": "Notes", "kind": "document", "limit": 5, **params},
            headers=headers("ben-test"),
        )
        assert r.status_code == 200, r.text
        return r.json()

    first = page()
    assert first["total"] == 65
    second = page(cursor=first["next_cursor"])
    assert second["total"] == 65
    seen = []
    visible = files.file_visible

    def record(c, auth, who, row, cache):
        seen.append(row["id"])
        return visible(c, auth, who, row, cache)

    monkeypatch.setattr(files, "file_visible", record)
    assert page(cursor=first["next_cursor"], include_total=False) == {**second, "total": None}
    assert seen == [f"note-{i:03d}" for i in range(114, 53, -1)]
    assert [r["id"] for r in second["files"]] == [f"note-{i:03d}" for i in range(59, 54, -1)]
    assert second["has_more"]
    assert (
        api.get("/api/v2/bots/ops/files?cursor=x&include_total=false", headers=headers("ben-test")).status_code == 422
    )


def test_failed_recursive_prefetch_can_retry_without_partial_attempt_answers(api, monkeypatch):
    from backend import files
    from backend.store import encode

    _, attempt = turn(api)
    fid = publish(api, attempt).json()["file"]["id"]
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO pages(file_id,created_at,updated_at) VALUES(?,'now','now')", (fid,))
        tid = H.task_create(c, "human:ben", "Private input", "Draft", "human:ben", private=True, lint=False)["id"]
        c.execute(
            "UPDATE messages SET refs=? WHERE id=(SELECT message_id FROM jobs WHERE id=?)",
            (encode({"task": tid, "target": fid}), attempt["job_id"]),
        )
        msg = H.task_comment(c, "human:ben", tid, "Draft", wake=False)["id"]
        c.execute("UPDATE messages SET refs=? WHERE id=?", (encode({"target": fid, "turn_id": attempt["id"]}), msg))
        c.execute("INSERT INTO message_assets SELECT ?,blob_id FROM bot_file_versions WHERE file_id=?", (msg, fid))
        message = H.message(c, msg)
        with monkeypatch.context() as patch:

            def fail(*args):
                raise RuntimeError("interrupted")

            patch.setattr(task_privacy, "_prime_inputs", fail)
            with pytest.raises(RuntimeError, match="interrupted"):
                task_privacy.prime_messages(c, [message])
        assert ("attempt_tasks", attempt["id"]) not in read_cache.cache(c)
        task_privacy.prime_messages(c, [message])
        assert tid in read_cache.cache(c)[("attempt_tasks", attempt["id"])]
        assert not task_privacy.attempt_readable(c, "human:cara", attempt["id"])
        assert files.page_rows(c, [fid])[fid]["id"] == fid


def test_listed_reference_skips_an_outsiders_origin_but_still_batches_it_for_a_manager(api, monkeypatch):
    from backend import files
    from backend.tests.helpers.page_audience import edit as set_audience, promoted

    fid, _ = promoted(api)
    set_audience(api, fid, {"people": ["ben"]})
    store, auth = api.app.state.store, api.app.state.auth
    readers = store.settings.test_identities
    batches = []
    prime = task_privacy._prime_blob_links

    def record(c, bids):
        batches.append(set(bids))
        return prime(c, bids)

    monkeypatch.setattr(task_privacy, "_prime_blob_links", record)
    with store.read_transaction() as c:
        bid = c.execute("SELECT blob_id FROM bot_file_versions WHERE file_id=?", (fid,)).fetchone()[0]
        assert fid in files.page_ref_denials(c, auth, readers["cara-test"], fid)
        assert not batches
        assert not files.page_ref_denials(c, auth, readers["ana-test"], fid)
        assert batches == [{bid}]
