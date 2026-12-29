"""Wave 11B: a task list with a page its reader may not open costs one lookup of that page's names, not one per string,
and a brief list asked for without links never reads them. What each reader is shown stays the same."""

import json
from collections import Counter

import pytest

from backend import files
from backend.auth import Identity
from backend.store import H
from backend.tests.helpers.api import get, post
from backend.tests.helpers.page_audience import edit, promoted
from backend.tests.helpers.task_privacy_reads import traced

BEN = Identity("human:ben", "human", "ben@acme.example")
CARA = Identity("human:cara", "human", "cara@acme.example")
HIDDEN = {"removed": True, "label": "A page you can't open"}
# The list's own read of its rows' links. The one that finds conflicting pull requests for `turn` (pr_conflicts.py) stays.
LINKS = "SELECT id,task_id,kind,url,title,state,added_by,"


def _denied_page(api):
    """A page Ben may open and Cara may not."""
    fid, _ = promoted(api)
    edit(api, fid, {"people": ["ben"]})
    return fid


def _shown(api, who, refs):
    with api.app.state.store.read_transaction() as c:
        return files.readable_page_refs(c, api.app.state.auth, who, refs)


def _rows(n):
    return [
        {
            "id": f"{i:032x}",
            "title": f"Task {i}",
            "owner_id": "human:ana",
            "turn": {"state": "person", "who": "human:ben", "reason": f"Reason {i}"},
            "tags": [{"id": f"tag{i}", "name": "Ops"}],
        }
        for i in range(n)
    ]


def _calls(api, monkeypatch, refs):
    """What Cara is shown, and how often each lookup ran for it."""
    calls = Counter()
    with monkeypatch.context() as m:
        for name in ("page_references", "page_identities"):

            def counted(*args, _name=name, _real=getattr(files, name), **kw):
                calls[_name] += 1
                return _real(*args, **kw)

            m.setattr(files, name, counted)
        shown = _shown(api, CARA, refs)
    return shown, dict(calls)


@pytest.mark.parametrize("n", [5, 20])
def test_lookups_do_not_grow_with_the_list(api, monkeypatch, n):
    fid = _denied_page(api)
    rows = _rows(n)
    shown, calls = _calls(api, monkeypatch, rows)
    assert shown is rows
    assert calls == {"page_references": 1, "page_identities": 1}

    rows[2]["turn"]["reason"] = "page:" + fid
    shown, calls = _calls(api, monkeypatch, rows)
    assert shown == [{**row, "turn": HIDDEN} if i == 2 else row for i, row in enumerate(rows)]
    # Which pages the list names, the denied page's names in it, and the one value that holds one.
    assert calls == {"page_references": 2, "page_identities": 3}


def test_a_list_cleaned_for_its_options_alone_looks_up_no_string(api, monkeypatch):
    """An open question's options are cleaned by title even when the list names no denied page."""
    _denied_page(api)
    rows = _rows(20)
    rows[1]["turn"]["options"] = [{"label": "Yes"}, {"label": "No"}]
    shown, calls = _calls(api, monkeypatch, rows)
    assert shown == rows
    # Which pages the list names, and the pages of the one task that asks (hidden_titles).
    assert calls == {"page_references": 1, "page_identities": 2}


def test_every_name_of_a_denied_page_is_still_found_wherever_it_is(api):
    fid = _denied_page(api)
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO page_identities(identity,file_id) VALUES('purged-blob',?)", (fid,))
        blob, digest = c.execute("SELECT blob_id,digest FROM bot_file_versions WHERE file_id=?", (fid,)).fetchone()
    assert blob and digest
    names = [
        fid,
        fid + "@1",
        "page:" + fid,
        "/api/v2/files/" + fid,
        "/api/v2/pages/" + fid + "/versions/1",
        "https://acme.example/#/page/" + fid,
        "https://acme.example/#/page/fi\tle-" + fid[5:],
        "page%3A" + fid,
        blob,
        "blob:" + blob,
        "/api/v2/files/" + blob + "?download=1",
        digest,
        "purged-blob",
    ]
    for name in names:
        item = {"title": "Secret plan", "url": name}
        refs = {
            "id": "t1",
            "title": "Close May",
            "item": item,
            "deep": [{"rows": [item, {"title": "Open"}]}],
            "strings": ["Open", name],
            "stored": json.dumps({"kept": "Open", "item": item}),
            "asked": {"text": "Which?", "source": {"refs": [name]}},
        }
        expected = {
            "id": "t1",
            "title": "Close May",
            "item": HIDDEN,
            "deep": [{"rows": [HIDDEN, {"title": "Open"}]}],
            "strings": ["Open", HIDDEN],
            "asked": HIDDEN,
        }
        shown = _shown(api, CARA, refs)
        assert json.loads(shown.pop("stored")) == {"kept": "Open", "item": HIDDEN}, name
        assert shown == expected, name
        assert _shown(api, CARA, {**refs, "url": name}) == HIDDEN, name
        assert _shown(api, BEN, refs) == refs, name


def test_words_from_a_denied_page_are_hidden_when_their_refs_start_with_a_space(api):
    """Refs stored as JSON after a space still say which pages the words came from. The scan of the whole value reads
    only JSON that starts at once, so these names are not among those it finds."""
    fid = _denied_page(api)
    with api.app.state.store.transaction() as c:
        c.execute("INSERT INTO page_identities(identity,file_id) VALUES('purged-blob',?)", (fid,))
        blob, digest = c.execute("SELECT blob_id,digest FROM bot_file_versions WHERE file_id=?", (fid,)).fetchone()
    for name in (blob, digest, "purged-blob"):
        for space in ("", " ", "\n\t"):
            message = {
                "id": "m1",
                "body": "Secret numbers",
                "refs": space + json.dumps({"body_sources": [name]}),
                "item": {"url": "page:" + fid},
            }
            assert (name in {found for found, _ in files._names(message)[1]}) is (not space)
            shown = _shown(api, CARA, message)
            assert shown["body"] == "A page you can't open", (name, space)
            assert shown["item"] == HIDDEN
            assert _shown(api, BEN, message) == message


def test_a_digest_a_denied_page_shares_hides_only_what_names_that_page(api):
    """A structure that names its own live file keeps the digest of its own bytes, though a denied page has them too."""
    denied = _denied_page(api)
    mine = "file-" + "b" * 24
    with api.app.state.store.transaction() as c:
        for table, key in (("bot_files", "id"), ("pages", "file_id"), ("bot_file_versions", "file_id")):
            row = dict(c.execute(f"SELECT * FROM {table} WHERE {key}=?", (denied,)).fetchone())
            row[key] = mine
            if table == "bot_files":
                row["identity"] = "mine"
            if table == "pages":
                row["audience"] = json.dumps({"everyone": True})
            columns = ",".join(row)
            c.execute(f"INSERT INTO {table}({columns}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
        digest = row["digest"]
    refs = [{"file": mine, "digest": digest}, {"file": denied, "digest": digest}, {"digest": digest}]
    assert _shown(api, CARA, refs) == [refs[0], HIDDEN, HIDDEN]


def _linked_tasks(api):
    """Three open tasks everyone reads, each with a pull request; the first also links a page Cara may not open."""
    fid = _denied_page(api)
    made = [
        post(api, "tasks", {"owner": "ana", "title": f"Agenda {i}", "body": "Please review.", "private": False})
        for i in range(3)
    ]
    with api.app.state.store.transaction() as c:
        for i, task in enumerate(made):
            c.execute(
                "INSERT INTO task_links(id,task_id,kind,url,title,state,added_by,created_at,repo,number) "
                "VALUES(?,?,'pr',?,'Fix','open','human:ana',?,'acme/app',?)",
                (f"pr{i}", task["id"], f"https://github.com/acme/app/pull/{i}", H.now(), i),
            )
        c.execute(
            "INSERT INTO task_links(id,task_id,kind,url,title,added_by,created_at) "
            "VALUES('secret',?,'link',?,'Secret plan','human:ana',?)",
            (made[0]["id"], "https://acme.example/#/page/" + fid, H.now()),
        )
    return fid, made


def _listed(api, query):
    """The rows Cara's list answers by id, and the statements it ran."""
    answer, statements = traced(api, lambda: get(api, "tasks?" + query, "cara-test"))
    return {row["id"]: row for row in answer["tasks"]}, statements


def test_a_brief_list_without_links_never_reads_them(api):
    _, made = _linked_tasks(api)
    ids = {task["id"] for task in made}
    board = f"pipeline={made[0]['pipeline_id']}&stage={made[0]['stage_id']}"
    cursor = get(api, "tasks?limit=1", "cara-test")["cursor"]
    with api.app.state.store.transaction() as c:
        # A link that names a page also costs that page's own checks: without one, only the read of the links differs.
        c.execute("DELETE FROM task_links WHERE id='secret'")
        for tid in ids:
            c.execute("UPDATE tasks SET title=title||'!' WHERE id=?", (tid,))
    for query in (
        "limit=50",
        board + "&per_stage_limit=20",
        board + "&sort=priority",
        "search=agenda&rank=search",
        "changed_after=" + cursor,
    ):
        query += "&brief=true"
        _listed(api, query)  # fills what is shared across requests
        whole, with_links = _listed(api, query)
        lean, without = _listed(api, query + "&links=false")
        assert ids <= whole.keys(), query
        assert [sum(sql.startswith(LINKS) for sql in ran) for ran in (with_links, without)] == [1, 0], query
        assert len(with_links) - len(without) == 1, query
        assert lean == {tid: {k: v for k, v in row.items() if k != "links"} for tid, row in whole.items()}, query


def test_a_whole_list_without_links_still_reads_them_for_its_pull_request_state(api):
    _, made = _linked_tasks(api)
    rows, statements = _listed(api, "limit=50&links=false")
    assert sum(sql.startswith(LINKS) for sql in statements) == 1
    for task in made:
        assert rows[task["id"]]["pr_state"] == "open" and "links" not in rows[task["id"]]


def test_a_link_to_a_denied_page_hides_the_link_and_a_title_naming_one_hides_the_task(api):
    fid, made = _linked_tasks(api)
    first, second = made[0]["id"], made[1]["id"]
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE tasks SET title=? WHERE id=?", ("page:" + fid, second))
    answers = {}
    for query in ("limit=50&brief=true", "limit=50&brief=true&links=false"):
        answers[query] = get(api, "tasks?" + query, "cara-test")["tasks"]
        assert fid not in json.dumps(answers[query]) and "Secret plan" not in json.dumps(answers[query])
        assert HIDDEN in answers[query]
        assert second not in {row.get("id") for row in answers[query]}
    whole, lean = ({row["id"]: row for row in rows if "id" in row} for rows in answers.values())
    assert [link.get("kind") or link for link in whole[first]["links"]] == ["pr", HIDDEN]
    assert "links" not in lean[first]
