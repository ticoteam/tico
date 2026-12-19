"""Finding page links costs time only for text that could name a page (perf P08), and finds every form a page can be
named in: the page ids named outright and the candidate identities the lookup resolves."""

import json
import random
from urllib.parse import unquote, urlsplit

from backend import files
from backend.auth import Identity
from backend.tests.helpers.page_audience import edit, promoted

FID = "file-" + "0123456789abcdef01234567"
OTHER = "file-" + "fedcba9876543210fedcba98"
DIGEST = "a" * 64
BLOB = "6f1c0a52-8d1e-4c43-9a57-3c9f1b6e2d10"

PAGE_FORMS = [
    FID,
    FID + "@3",
    FID + "/versions",
    FID + "/versions/3",
    FID + "/meta",
    FID + "/thumb",
    FID + "/poster",
    FID + "/activity",
    FID + "?version=2",
    "page:" + FID,
    "page:" + FID + "@1",
    "#/page/" + FID,
    "#/page/" + FID + "?version=1",
    "/pages/" + FID,
    "/files/" + FID,
    "/api/pages/" + FID,
    "/api/v2/pages/" + FID,
    "/api/v2/files/" + FID,
    "/api/v2/files/" + FID + "/versions/3",
    "https://acme.example/app/#/page/" + FID,
    "https://acme.example/#/page/" + FID + "?version=1",
    "http://acme.example/api/v2/files/" + FID,
    "HTTPS://acme.example/api/v2/pages/" + FID,
    " https://acme.example/#/page/" + FID,
    "ht\ttps://acme.example/#/page/" + FID,
    # urlsplit drops every tab, CR and LF before it splits, so a wrapped app URL still names the page
    "https://acme.example/#/page/fi\tle-" + FID[5:],
    "https://acme.example/#/page/file\n-" + FID[5:],
    "https://acme.example/pages/fil\re-" + FID[5:],
    "page%3A" + FID,
    "%66ile-0123456789abcdef01234567",
    "%2Fapi%2Fv2%2Ffiles%2F" + FID,
]

# JSON inside a string names the page through its keys and values, never as a whole
IN_JSON = [
    json.dumps({"file": FID, "text": "see it"}),
    json.dumps([{"page_id": FID + "@2"}, DIGEST]),
    json.dumps({"refs": json.dumps({"files": [FID]})}),
]

# bytes, previews and digests: candidates only, resolved by the lookup
CANDIDATES = [
    (DIGEST, DIGEST),
    (DIGEST.upper(), DIGEST.upper()),
    (BLOB, BLOB),
    ("blob:" + BLOB, BLOB),
    ("file:" + BLOB, BLOB),
    ("page:" + DIGEST, DIGEST),
    ("/api/v2/files/" + BLOB, BLOB),
    ("/files/" + DIGEST + "/raw", DIGEST),
    (BLOB + "?download=1", BLOB),
    (BLOB + "@2", BLOB),
    ("https://acme.example/api/v2/files/" + BLOB, BLOB),
    ("http:" + BLOB, BLOB),
    ("HTTP:" + BLOB, BLOB),
    ("Https:" + DIGEST, DIGEST),
    ("\nhttp:" + BLOB, BLOB),
    ("logo-p", "logo-p"),
    ("blob-bench00000001-001", "blob-bench00000001-001"),
]

# none of these names a page
PLAIN = [
    # outside an app URL a tab or newline stays in the id, which then names nothing
    "/pages/file\n-" + FID[5:],
    "page:fi\rle-" + FID[5:],
    "fi\tle-" + FID[5:],
    "h\ttp:" + BLOB,
    "[1, 2, 3]",
    "{not json",
    "[",
    "",
    " ",
    "open",
    "Weekly numbers",
    "2026-11-13T04:24:49.203726Z",
    "2026-11-13 04:24:49",
    "bot:ops",
    "human:ana",
    "task:" + BLOB,
    "conversation:" + BLOB,
    "page:",
    "file:",
    "blob:",
    "blob:x?y",
    "page:x@y",
    "Can you check? It is late.",
    "Mail ana@acme.example about it",
    "and/or",
    "50% done",
    "#3",
    "a:b:c",
    "1:2",
    ":leading colon",
    "-x:y",
    "Ünïcode: Ελληνικά",
    "https://acme.example/blog/post?x=1",
    "http://[::1",
    "http://ex℀ample.com/x",
    "mailto:ana@acme.example",
    "file-short",
    "file-0123456789abcdef0123456",
    "the file-0123456789abcdef01234567 is here",
    "\x00http:" + BLOB,
    "tab\there: x",
]

FORMS = PAGE_FORMS + IN_JSON + [form for form, _ in CANDIDATES] + PLAIN


def fuzz(seed, count):
    """Strings built from the pieces the recognizer reads, in random order, to reach the corners the list misses."""
    rng = random.Random(seed)
    pieces = [
        "http", "https", "HTTP", ":", "//", "/", "?", "@", "#", "%", "%3A", "%2F", "%66", "file-", FID, BLOB, DIGEST,
        "page:", "blob:", "file:", "/api/v2/files/", "/pages/", "#/page/", "versions", "3", " ", "\t", "\n", "\x01",
        "acme.example", "[", "]", "{", "}", '"', ",", "ana", "Ω", "℀",
        "fi", "le-", "\r", FID[5:],  # a "file-" split by a tab or newline is reachable
    ]  # fmt: skip
    return ["".join(rng.choice(pieces) for _ in range(rng.randint(1, 6))) for _ in range(count)]


def answer():
    """An answer shaped like a task read: comments, events and messages, with pages named under the keys and in text."""
    return {
        "task": {"id": BLOB, "title": "Weekly review", "created_at": "2026-11-13T04:24:49Z", "owner": "bot:ops"},
        "comments": [{"id": str(i), "text": text, "actor": "human:ana"} for i, text in enumerate(FORMS)],
        "events": [
            {"kind": "file", "detail": {"file_id": FID, "digest": DIGEST, "thumb": BLOB}},
            {"kind": "page", "detail": json.dumps({"page": OTHER + "@2", "blob": BLOB})},
            {"kind": "asked", "options": [{"label": "Yes", "source": "page:" + FID}, ("tuple", DIGEST)]},
        ],
        "messages": [{"body": s, "refs_json": json.dumps({"file": FID})} for s in fuzz(1, 50)],
    }


def test_every_form_names_exactly_its_page():
    for value in PAGE_FORMS:
        assert files.page_reference(value) == FID, repr(value)
        assert files._names(value)[0] == {FID}, repr(value)
    for value in IN_JSON:
        assert files.page_reference(value) is None, repr(value)
        assert files._names(value)[0] == {FID}, repr(value)
    for value, bare in CANDIDATES:
        assert files.page_reference(value) is None, repr(value)
        assert files._names(value) == (set(), [(bare, None)]), repr(value)
        assert files._names(value, {OTHER})[1] == [(bare, {OTHER})], repr(value)
    for value in PLAIN:
        assert files.page_reference(value) is None, repr(value)
        assert files._names(value)[0] == set(), repr(value)
    assert files._names({"file_id": FID, "digest": DIGEST})[1] == [(FID, {FID}), (DIGEST, {FID})]
    assert files._names(answer())[0] == {FID, OTHER}
    for value in fuzz(7, 4000):
        ref = files.page_reference(value)
        assert ref is None or (ref.startswith("file-") and ref in files._names(value)[0]), repr(value)


def test_plain_text_is_not_parsed(monkeypatch):
    """An answer naming no page (ids, times, actors, sentences) never reaches the URL parser or the unescaper: the
    cost of a scan is a look at each value, and the parse only for text that could name a page."""
    calls = []
    if kept := getattr(files, "_cached_string_names", None):
        kept.cache_clear()  # a scan kept from another test would hide the parse
    monkeypatch.setattr(files, "urlsplit", lambda *a, **k: calls.append(a) or urlsplit(*a, **k))
    monkeypatch.setattr(files, "unquote", lambda *a, **k: calls.append(a) or unquote(*a, **k))
    plain = {
        "task": {"id": BLOB, "title": "Weekly review", "status": "open", "created_at": "2026-11-13T04:24:49Z"},
        "comments": [
            {
                "id": f"{i:08d}-8d1e-4c43-9a57-3c9f1b6e2d10",
                "actor": "human:ana",
                "text": f"Update {i}. The totals match the ledger, except two refunds. Can you check? Thanks.",
                "created_at": f"2026-11-13T04:{i % 60:02d}:49.203726Z",
                "count": i,
                "flags": [True, None, 1.5],
            }
            for i in range(500)
        ],
    }
    found, names = files._names(plain)
    assert found == set() and len(names) > 2000
    assert calls == []
    # A value that does name a page is still parsed, and found.
    assert files._names({"text": "page:" + FID})[0] == {FID}
    assert calls


def test_clean_up_is_needed_for_a_placeholder_or_an_unsourced_answer():
    deep = {"a": [{"b": {"c": [{"removed": True, "label": "A deleted page"}]}}]}
    cases = [
        (answer(), False),
        (deep, True),
        ({"removed": True, "label": "A page you can't open"}, True),
        ({"removed": True, "label": "Something else"}, False),
        ({"removed": "yes", "label": "A deleted page"}, False),
        ({"answers": {"q1": ["Yes"]}}, True),
        ({"answers": ["Yes"]}, False),
        ({"options": [{"label": "Yes"}]}, True),
        ({"options": [{"label": "Yes", "source": "page:" + FID}, {"label": "No", "file": FID}]}, False),
        ({"options": ["Yes", "No"]}, False),
        ({"options": []}, False),
        ({"options": None}, False),
        ({"x": ({"removed": True, "label": "A deleted page"},)}, False),  # a tuple is not walked
        ([[{"options": [{"label": "Maybe", "source": ""}]}]], True),
        ("page:" + FID, False),
        (None, False),
    ]
    for value, marked in cases:
        assert files._marked(value) is marked, repr(value)


def test_a_link_split_by_a_tab_or_newline_still_hides_the_page(api):
    """urlsplit drops tabs and newlines, so a wrapped link names the page as it did before: a reader who may not open
    it gets the placeholder, not the link and the page's title."""
    fid, _ = promoted(api)
    edit(api, fid, {"people": ["ben"]})
    split = "https://acme.example/#/page/fi\tle-" + fid[5:]
    refs = [
        {"page": split, "title": "Secret plan"},
        {"text": "see", "link": split},
        {"page": "https://acme.example/pages/file\n-" + fid[5:] + "@1", "title": "Secret plan"},
    ]
    auth = api.app.state.auth
    with api.app.state.store.read() as c:
        files.prime_page_references(c, [refs])
        shown = files.readable_page_refs(c, auth, Identity("human:cara", "human", "cara@acme.example"), refs)
        assert shown == [{"removed": True, "label": "A page you can't open"}] * 3
        assert files.readable_page_refs(c, auth, Identity("human:ben", "human", "ben@acme.example"), refs) == refs
