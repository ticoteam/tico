"""A bot's Files rail: search and kind narrow the newest-first list, recent means the content changed, and the files a
bot names in its messages resolve to links (docs/files.md)."""

import base64
import threading

from backend import file_library
from backend.tests.helpers.api import headers, post
from backend.tests.helpers.automation_api import as_bot
from backend.tests.helpers.files import publish, turn
from backend.tests.helpers.office_files import PKG, R, W, bomb, docx, locked_pdf, pack, text_pdf

SEPT = 1757000000  # 2025-09-04T15:33:20Z, an old commit's time


def page(api, query="", who="ben-test"):
    r = api.get("/api/v2/bots/ops/files?" + query, headers=headers(who))
    assert r.status_code == 200, r.text
    return r.json()


def titles(body):
    return [f["title"] for f in body["files"]]


def put(api, attempt, path, text="x", **fields):
    r = publish(api, attempt, path.rsplit("/", 1)[-1], text, path=path, **fields)
    assert r.status_code == 200, r.text
    return r.json()["file"]["id"]


def test_search_and_kind_narrow_the_newest_first_list_and_page_on(api):
    _, attempt = turn(api)
    put(api, attempt, "reports/launch-plan.md", "# Launch plan\n\nMonday.")
    put(api, attempt, "drafts/2026-11-11-winberg-reply/letter.docx")
    put(api, attempt, "reports/traffic.csv", "page,visits\n/home,1\n")
    put(api, attempt, "reports/launch-budget.csv", "line,cost\nads,1\n")
    assert titles(page(api, "q=winberg")) == ["letter.docx"], "a folder's name finds the file under it"
    assert titles(page(api, "q=monday")) == ["launch-plan.md"], "the text Library search reads"
    assert titles(page(api, "q=launch")) == ["launch-budget.csv", "launch-plan.md"], "still newest first"
    assert titles(page(api, "kind=data")) == ["launch-budget.csv", "traffic.csv"]
    assert titles(page(api, "kind=data&q=launch")) == ["launch-budget.csv"]
    assert page(api, "q=nothing-like-this")["total"] == 0
    first = page(api, "q=launch&limit=1")
    assert titles(first) == ["launch-budget.csv"] and first["total"] == 2 and first["has_more"]
    rest = page(api, "q=launch&limit=1&cursor=" + first["next_cursor"])
    assert titles(rest) == ["launch-plan.md"] and not rest["has_more"]
    assert api.get("/api/v2/bots/ops/files?kind=word", headers=headers("ben-test")).status_code == 422
    assert page(api, "q=winberg", who="cara-test")["files"] == [], "a private chat's file stays out of a search"


def test_recent_is_when_the_content_changed_not_when_it_was_copied(api):
    _, attempt = turn(api)
    # A computer publishing a checkout for the first time: the file's commit time, not the copy's.
    old = put(api, attempt, "notes/2025-09-04-context.md", "# Context", modified=str(SEPT))
    new = put(api, attempt, "reports/2026-11-12-legal-review-pack.docx")
    listed = page(api)["files"]
    assert [f["id"] for f in listed] == [new, old]
    assert listed[1]["last_activity_at"].startswith("2025-09-04T15:33:20")
    # The bug: the same bytes sent again (a new computer, a lost outbox) moved the old file to the top.
    put(api, attempt, "notes/2025-09-04-context.md", "# Context")
    put(api, attempt, "notes/2025-09-04-context.md", "# Context", modified=str(SEPT + 86400 * 400))
    assert [f["id"] for f in page(api)["files"]] == [new, old], "an unchanged publish is no activity"
    # A file copied before uploads carried a time goes back to when it was written, once its time arrives.
    copied = put(api, attempt, "notes/2025-09-05-call.md", "# Call")
    assert [f["id"] for f in page(api)["files"]] == [copied, new, old]
    put(api, attempt, "notes/2025-09-05-call.md", "# Call", modified=str(SEPT + 86400))
    listed = page(api)["files"]
    assert [f["id"] for f in listed] == [new, copied, old]
    assert listed[1]["last_activity_at"].startswith("2025-09-05") and listed[1]["first_activity_at"].startswith(
        "2025-09-05"
    )
    # A real edit is activity; a time in the future or nonsense is the server's own clock.
    put(api, attempt, "notes/2025-09-04-context.md", "# Context, revised", modified="4102444800")
    put(api, attempt, "notes/2025-09-05-call.md", "# Call, revised", modified="not a time")
    assert [f["id"] for f in page(api)["files"]] == [copied, old, new]


def test_the_files_a_bot_names_resolve_to_one_file_or_none(api):
    _, attempt = turn(api)
    pack = put(api, attempt, "reports/2026-11-12-legal-review-pack.docx")
    paiva = put(api, attempt, "drafts/2026-11-10-paiva-reply/notes-for-chris.docx")
    put(api, attempt, "drafts/2026-11-11-winberg-reply/notes-for-chris.docx")
    said = [
        "reports/2026-11-12-legal-review-pack.docx",
        "2026-11-12-legal-review-pack.docx",
        "/home/bot/checkout/reports/2026-11-12-legal-review-pack.docx",
        "drafts/2026-11-10-paiva-reply/notes-for-chris.docx",
        "notes-for-chris.docx",
        "reports/missing.docx",
    ]
    query = "&".join("m=" + s for s in said)
    r = api.get("/api/v2/bots/ops/files/mentions?" + query, headers=headers("ben-test"))
    assert r.status_code == 200, r.text
    found = {k: v["id"] for k, v in r.json()["files"].items()}
    assert found == {said[0]: pack, said[1]: pack, said[2]: pack, said[3]: paiva}, "two of a name is no guess"
    other = api.get("/api/v2/bots/ops/files/mentions?" + query, headers=headers("cara-test"))
    assert other.status_code == 200 and other.json()["files"] == {}, "only files the reader sees"


def test_each_file_says_the_kind_its_filter_takes(api):
    """A file's stored kind and the list's `kind` filter used different words, so an agent filtering with the word it
    was shown missed files (a page stored as "document" only matches kind=page) or was refused (kind=spreadsheet)."""
    from backend.tests.helpers.pages import page as publish_page

    _, attempt = turn(api)
    sheet = put(api, attempt, "reports/traffic.csv", "page,visits\n/home,1\n")
    note = put(api, attempt, "reports/plan.md", "# Plan")
    made = publish_page(api, attempt)
    assert made.status_code == 200, made.text
    weekly = made.json()["page"]["file_id"]
    listed = {f["id"]: f for f in page(api)["files"]}
    assert (listed[weekly]["kind"], listed[weekly]["library_kind"]) == ("document", "page"), "stored kind unchanged"
    assert (listed[sheet]["kind"], listed[sheet]["library_kind"]) == ("spreadsheet", "data")
    assert listed[note]["library_kind"] == "document"
    for fid, f in listed.items():
        assert fid in {g["id"] for g in page(api, "kind=" + f["library_kind"])["files"]}, f
    total = sum(page(api, "kind=" + k)["total"] for k in ("page", "document", "image", "data", "media", "other"))
    assert total == page(api)["total"], "each file is under exactly one library_kind"
    info = api.get(f"/api/v2/files/{weekly}/info", headers=headers("ben-test"))
    assert info.status_code == 200 and info.json()["file"]["library_kind"] == "page"
    named = api.get("/api/v2/bots/ops/files/mentions?m=reports/traffic.csv", headers=headers("ben-test")).json()
    assert named["files"]["reports/traffic.csv"]["library_kind"] == "data"
    refused = api.get("/api/v2/bots/ops/files?kind=spreadsheet", headers=headers("ben-test"))
    assert refused.status_code == 422 and "filter with data" in refused.text


def test_the_agent_file_list_tool_passes_the_kind_filter():
    from clients.commands.content import files_list

    class Api:
        def get(self, path, **params):
            self.call = (path, params)
            return {}

    api = Api()
    files_list(api, {"bot": "ops", "kind": "page"})
    assert api.call == ("bots/ops/files", {"limit": None, "cursor": None, "kind": "page"})


# ---------------------------------------------------------------------------------------- words inside PDF and Word
def office(api, attempt, name, data):
    """Publish a PDF or Word file's bytes, as a bot's computer does."""
    r = publish(api, attempt, name, None, content_base64=base64.b64encode(data).decode())
    assert r.status_code == 200, r.text
    return r.json()["file"]["id"]


def found(api, q, who="ben-test"):
    """Library search: {file id: excerpt}."""
    r = api.get("/api/v2/files/search?q=" + q, headers=headers(who))
    assert r.status_code == 200, r.text
    return {hit["id"]: hit["excerpt"] for hit in r.json()["results"]}


def background(api):
    """The background pass, run until it has nothing left (the server runs it every minute), in a bounded number of
    calls: a pass that never empties its queue fails here instead of hanging."""
    for _ in range(20):
        if not file_library.backfill(api.app.state.store, api.app.state.blobs):
            return
    raise AssertionError("the background pass never finished")


def word(*runs):
    """A .docx whose one paragraph holds these runs; a run (text, True) is bold. Its first line is a heading."""
    body = "".join(
        "<w:r>" + ("<w:rPr><w:b/></w:rPr>" if bold else "") + f"<w:t xml:space='preserve'>{text}</w:t></w:r>"
        for text, bold in runs
    )
    return pack(
        {
            "_rels/.rels": f'<?xml version="1.0"?><Relationships xmlns="{PKG}">'
            f'<Relationship Id="rId1" Type="{R}/officeDocument" Target="word/document.xml"/></Relationships>',
            "word/document.xml": f'<?xml version="1.0"?><w:document xmlns:w="{W}"><w:body>'
            '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Supplier agreement</w:t></w:r></w:p>'
            f"<w:p>{body}</w:p></w:body></w:document>",
        }
    )


def test_a_word_in_the_body_of_a_word_file_or_a_pdf_finds_it_with_an_excerpt(api):
    _, attempt = turn(api)
    letter = office(
        api, attempt, "agreement.docx", word(("Signed with ", False), ("Harbour Logistics", True), (".", False))
    )
    cert = office(
        api, attempt, "certificate.pdf", text_pdf("Insurance certificate", "Cover", "Harbour Logistics renewal")
    )
    assert found(api, "agreement") == {letter: ""}, "the name finds it at once, as today"
    background(api)
    hits = found(api, "harbour")
    assert set(hits) == {letter, cert}
    assert hits[letter] == "Supplier agreement Signed with Harbour Logistics.", "plain words: no # or ** marks"
    assert "Harbour Logistics renewal" in hits[cert], "page 3 of the PDF"
    assert found(api, "harbour", who="cara-test") == {}, "a file the viewer may not read stays hidden"


def test_publishing_a_pdf_reads_none_of_it_until_the_background_pass(api, monkeypatch):
    """A 25 MB PDF uploads as fast as on main: its text is read later, in the background, never in the upload."""
    from backend import docs_import_run

    _, attempt = turn(api)
    calls = []
    real = docs_import_run.to_text
    monkeypatch.setattr(docs_import_run, "to_text", lambda *a, **k: calls.append(a[0]) or real(*a, **k))
    cert = office(api, attempt, "certificate.pdf", text_pdf("Harbour Logistics"))
    assert calls == [] and found(api, "harbour") == {}
    background(api)
    assert len(calls) == 1 and set(found(api, "harbour")) == {cert}


def test_a_new_version_drops_the_old_words_and_finds_the_new_ones_after_the_pass(api):
    _, attempt = turn(api)
    cert = office(api, attempt, "certificate.pdf", text_pdf("Harbour Logistics 2026"))
    background(api)
    assert set(found(api, "harbour")) == {cert}
    office(api, attempt, "certificate.pdf", text_pdf("Seaway Freight 2027"))
    assert found(api, "harbour") == {}, "a word only the old version had no longer finds it"
    background(api)
    assert found(api, "harbour") == {} and set(found(api, "seaway")) == {cert}


def test_a_file_that_cannot_be_read_is_found_by_its_name_and_the_pass_goes_on(api):
    _, attempt = turn(api)
    bad = {
        office(api, attempt, "scan.pdf", text_pdf("")): "scan",
        office(api, attempt, "locked.pdf", locked_pdf("Harbour Logistics")): "locked",
        office(api, attempt, "broken.pdf", b"%PDF-1.4\nnot really a pdf"): "broken",
        office(api, attempt, "bomb.docx", bomb("docx")): "bomb",
        office(
            api,
            attempt,
            "entities.docx",
            docx(
                [(None, "Harbour")],
                extra={"word/document.xml": '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "Harbour">]><x/>'},
            ),
        ): "entities",
    }
    good = office(api, attempt, "certificate.pdf", text_pdf("Harbour Logistics"))
    background(api)
    assert set(found(api, "harbour")) == {good}, "the readable file beside them is still read"
    for fid, name in bad.items():
        assert set(found(api, name)) == {fid}, name
    assert file_library.backfill(api.app.state.store, api.app.state.blobs) == 0, "each is tried once, not every pass"


def test_pdf_and_word_files_indexed_before_the_release_are_read_once(api):
    _, attempt = turn(api)
    old = [office(api, attempt, f"contract-{n}.pdf", text_pdf(f"Harbour Logistics clause {n}")) for n in range(3)]
    old.append(office(api, attempt, "letter.docx", docx([(None, "Harbour Logistics letter")])))
    store = api.app.state.store
    with store.transaction() as c:  # what main left: each held at its version with no text
        for fid in old:
            file_library.index(c, fid, 1, c.execute("SELECT title FROM bot_files WHERE id=?", (fid,)).fetchone()[0], "")
    assert found(api, "harbour") == {}
    background(api)
    assert set(found(api, "harbour")) == set(old)
    with store.transaction() as c:  # a later empty row (a scan read after the release) is never swept again
        file_library.index(c, old[0], 1, "contract-0.pdf", "")
    background(api)
    assert set(found(api, "harbour")) == set(old[1:])


def test_a_task_attachment_is_found_by_name_at_once_and_a_replacement_drops_the_old_words(api):
    """Review: attaching a file to a task skipped the title row, and replacing it kept the old words searchable."""
    tid = post(api, "tasks", {"title": "Renew the cover", "owner": "ops", "body": "Insurance."})["id"]
    token = as_bot(api, "ops")

    def attach(data, **fields):
        body = {"name": "certificate.pdf", "content_base64": base64.b64encode(data).decode(), **fields}
        return post(api, f"tasks/{tid}/files", body, token)["file_id"]

    cert = attach(text_pdf("Harbour Logistics 2026"))
    assert set(found(api, "certificate")) == {cert}, "found by its name before any pass"
    background(api)
    assert set(found(api, "harbour")) == {cert}
    assert attach(text_pdf("Seaway Freight 2027"), replaces=cert) == cert
    assert found(api, "harbour") == {}, "the old version's words leave with it"
    background(api)
    assert set(found(api, "seaway")) == {cert}


def test_slow_documents_do_not_hold_a_newer_upload_past_five_minutes(api, monkeypatch):
    """Review: up to five reads of up to 120 s each ran before any was saved, so a small PDF behind three slow uploads
    stayed unfound past five minutes. Each read is now saved at once, gets READ_SECONDS, and a pass starts none after
    PASS_SECONDS. Virtual time: a slow file takes the whole READ_SECONDS, the small one a second."""
    from backend import docs_import_run

    now = [0.0]
    real = docs_import_run.to_text

    def timed(name, data, **kw):
        text = real(name, data, **kw)
        now[0] += kw.get("time_limit", docs_import_run.TIME_LIMIT) if "Slow" in text else 1
        return text

    monkeypatch.setattr(file_library, "clock", lambda: now[0], raising=False)
    monkeypatch.setattr(docs_import_run, "to_text", timed)
    _, attempt = turn(api)
    small = office(api, attempt, "certificate.pdf", text_pdf("Harbour Logistics"))
    slow = [office(api, attempt, f"scan-{n}.pdf", text_pdf(f"Slow{n} survey")) for n in range(3)]  # newer: first
    passes = file_library.Passes(api.app.state.store, api.app.state.blobs, threading.Event())
    passes.one_pass()
    assert now[0] <= 45 + 30, "no read starts past the pass's 45 seconds; each gets 30"
    done = {fid for n, fid in enumerate(slow) if found(api, f"slow{n}")}
    assert done and found(api, "harbour") == {}, "each slow file read in the pass is searchable already"
    while not found(api, "harbour"):
        now[0] += 60  # the server rests a minute between passes
        passes.one_pass()
        assert now[0] <= 300, "found within five minutes of the upload"
    assert set(found(api, "harbour")) == {small}
