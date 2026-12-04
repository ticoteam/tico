"""Reads a custom frontend builds on (docs/custom-frontend.md): a run's steps a page at a time under the one-step read's
checks, a pipeline's visits as a feed, the task list by any linked URL, a link write that answers its task, and the
reads tagged by their bytes. Fictional people only: ana (owner), cara (human)."""

import json
from urllib.parse import quote

from backend import events as E
from backend import org_rule_check
from backend.tests.helpers.api import get, headers, post, setup_attempt
from backend.tests.helpers.openapi_v2 import conforms

MARKER = "TOOL-OUTPUT-MARKER-51c2"


def write(api, r, aid, *steps):
    post(
        api,
        f"attempts/{aid}/events",
        {"events": [{"seq": seq, "kind": kind, "payload": payload} for seq, kind, payload in steps]},
        token=r["token"],
    )


def started_run(api):
    r, msg, attempt = setup_attempt(api)
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t1"}, token=r["token"])
    return r, msg, attempt["id"]


def steps(api, aid, query="", token="ana-test", expected=200):
    got = api.get(f"/api/v2/runs/{aid}/steps?{query}", headers=headers(token))
    assert got.status_code == expected, got.text
    return got.json()


def walk(api, aid, query):
    """Every page of a run's steps, following next_after: the pages, and the seqs in the order they came."""
    pages, after = [], 0
    while True:
        page = steps(api, aid, f"{query}&after={after}")
        pages.append(page)
        if page["next_after"] is None:
            return pages, [s["seq"] for p in pages for s in p["steps"]]
        assert page["next_after"] > after
        after = page["next_after"]


def schema_check(api, operation, value):
    document = api.get("/api/v2/openapi.json", headers=headers()).json()
    by_id = {op["operationId"]: op for ops in document["paths"].values() for op in ops.values()}
    schema = by_id[operation]["responses"]["200"]["content"]["application/json"]["schema"]
    assert conforms(value, schema, document) is None, conforms(value, schema, document)


def test_a_runs_steps_page_is_compact_by_default_and_never_carries_tool_output(api):
    r, msg, aid = started_run(api)
    write(
        api,
        r,
        aid,
        (1, "delta", {"text": "Looking", "delta_kind": "text"}),
        (2, "tool", {"name": "bash", "output": MARKER * 6000}),
        (3, "tool", {"name": "bash", "output": MARKER}),
    )
    post(api, f"attempts/{aid}/complete", {"outcome": "completed", "text": "Done", "last_seq": 3}, token=r["token"])
    page = steps(api, aid)
    schema_check(api, "listRunSteps", page)
    assert (page["run_id"], page["bot"], page["conversation_id"]) == (aid, "ops", msg["conversation_id"])
    assert page["final_text"] == "Done" and page["finished_at"] and page["next_after"] is None
    first, big, small = page["steps"]
    assert first["seq"] == 1 and first["payload"]["text"] == "Looking"  # the reply's own words come whole
    assert big["compact"] and big["bytes"] > 6000 * len(MARKER) and small["compact"]
    assert MARKER not in json.dumps(page)
    # Asked whole, a small step comes whole; one over the step cap stays a signal, read by its own drill-down.
    full = steps(api, aid, "output=full")
    by_seq = {s["seq"]: s for s in full["steps"]}
    assert by_seq[3]["payload"]["output"] == MARKER and by_seq[2]["compact"] and "payload" not in by_seq[2]
    assert api.get(f"/api/v2/runs/{aid}/steps/2", headers=headers()).json()["output"]["payload"]["output"]


def test_a_runs_steps_page_stops_at_its_limit_or_its_bytes_and_resumes_without_a_gap(api):
    r, _, aid = started_run(api)
    # Twelve steps of about 60 KB: whole, five fill a 256 KB page.
    write(api, r, aid, *[(n, "tool", {"output": str(n % 10) * 60_000}) for n in range(1, 13)])
    pages, seqs = walk(api, aid, "output=full&limit=200")
    assert seqs == list(range(1, 13)) and len(pages) > 2
    assert all(len(json.dumps(p)) <= E.RUN_STEPS_BYTES + 4096 for p in pages)
    pages, seqs = walk(api, aid, "limit=5")
    assert seqs == list(range(1, 13)) and [len(p["steps"]) for p in pages] == [5, 5, 2]


def test_a_runs_steps_are_read_only_by_whom_the_one_step_read_serves(api):
    r, _, aid = started_run(api)
    write(api, r, aid, (1, "tool", {"output": "ok"}))
    steps(api, aid, token="cara-test", expected=404)  # cara may not read ana's room with ops
    steps(api, aid, token=r["token"], expected=403)  # a bot's run token is not a person's page
    steps(api, "no-such-run", expected=404)
    for query, code in (("after=-1", "after"), ("limit=0", "limit"), ("limit=201", "limit"), ("output=all", "output")):
        assert steps(api, aid, query, expected=422)["error"]["code"] == code


def test_a_reply_under_an_org_rules_check_leaves_its_words_and_final_text_out(api, monkeypatch):
    r, _, aid = started_run(api)
    write(api, r, aid, (1, "delta", {"text": "Secret draft", "delta_kind": "text"}), (2, "tool", {"output": "ok"}))
    monkeypatch.setattr(org_rule_check, "watched", lambda c, bot: True)
    for output in ("compact", "full"):
        page = steps(api, aid, f"output={output}")
        assert [s["seq"] for s in page["steps"]] == [2] and "Secret draft" not in json.dumps(page)
    monkeypatch.undo()
    post(api, f"attempts/{aid}/complete", {"outcome": "completed", "text": "Held", "last_seq": 2}, token=r["token"])
    assert steps(api, aid)["final_text"] == "Held"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE attempts SET result=? WHERE id=?", (json.dumps({"held_reply": True}), aid))
    page = steps(api, aid)
    assert page["final_text"] is None and [s["seq"] for s in page["steps"]] == [2]


def product(api):
    stage = {"owner": "assignee", "requirements": [{"kind": "owner_done"}]}
    record = {
        "name": "Product",
        "goal": "Specs that ship",
        "stages": [{"id": "spec", "name": "Spec", **stage}, {"id": "build", "name": "Build", **stage}],
    }
    post(api, "pipelines/product", record)


def task(api, title, private=False):
    body = {"title": title, "body": "As discussed.", "owner": "ana", "pipeline": "product", "private": private}
    return post(api, "tasks", body)


def visits(api, query="", token="ana-test", expected=200):
    got = api.get(f"/api/v2/pipelines/product/visits?{query}", headers=headers(token))
    assert got.status_code == expected, got.text
    return got.json()


def test_a_pipelines_visits_page_oldest_first_and_tail_from_the_cursor(api):
    product(api)
    one, two = task(api, "Saved carts"), task(api, "Guest checkout")
    post(api, f"tasks/{one['id']}/move", {"to": "build", "why": "The spec is in the PR"})
    whole = visits(api)
    schema_check(api, "listPipelineVisits", whole)
    rows = whole["visits"]
    assert [(v["task_id"], v["stage_id"]) for v in rows] == [
        (one["id"], "spec"),
        (two["id"], "spec"),
        (one["id"], "build"),
    ]
    assert rows[0]["how"] == rows[2]["entered_how"] == "pushed_past" and rows[2]["left_at"] is None
    assert rows[0]["number"] == one["number"] and whole["next_after"] is None
    assert [(v["entered_at"], v["id"]) for v in rows] == sorted((v["entered_at"], v["id"]) for v in rows)
    # One at a time, the same visits; then only what came since the last cursor.
    seen, after = [], None
    while True:
        page = visits(api, "limit=1" + (f"&after={after}" if after else ""))
        seen += page["visits"]
        if page["next_after"] is None:
            break
        after = page["next_after"]
    assert seen == rows
    post(api, f"tasks/{two['id']}/move", {"to": "build", "why": "Spec agreed"})
    later = visits(api, f"after={whole['cursor']}")
    assert [(v["task_id"], v["stage_id"]) for v in later["visits"]] == [(two["id"], "build")]
    assert visits(api, f"after={later['cursor']}") == {"visits": [], "next_after": None, "cursor": later["cursor"]}
    assert len(visits(api, "since=" + quote(rows[2]["entered_at"]))["visits"]) == 2


def test_a_pipelines_visits_leave_out_the_tasks_a_reader_may_not_read(api):
    product(api)
    hidden = task(api, "Quiet pricing", private=True)
    shown = task(api, "Saved carts")
    assert api.get(f"/api/v2/tasks/{hidden['id']}", headers=headers("cara-test")).status_code == 404
    assert {v["task_id"] for v in visits(api)["visits"]} == {hidden["id"], shown["id"]}
    assert [v["task_id"] for v in visits(api, token="cara-test")["visits"]] == [shown["id"]]


def test_a_pipelines_visits_refuse_what_they_do_not_take(api):
    product(api)
    for query, code in (
        ("after=not-a-cursor", "after"),
        ("after=WyJhIl0", "after"),  # ["a"]: one part, not two
        ("limit=0", "limit"),
        ("limit=501", "limit"),
        ("since=yesterday", "since"),
    ):
        assert visits(api, query, expected=422)["error"]["code"] == code
    assert api.get("/api/v2/pipelines/nope/visits", headers=headers()).status_code == 404


def tasks_linking(api, url, token="ana-test", extra=""):
    return [t["id"] for t in get(api, f"tasks?link_url={quote(url, safe='')}{extra}", token=token)["tasks"]]


def test_a_task_list_finds_the_tasks_linking_any_url(api):
    card = post(api, "tasks", {"title": "Ship the card", "body": "x", "owner": "ana"})
    other = post(api, "tasks", {"title": "Ship another card", "body": "x", "owner": "ana"})
    hidden = post(api, "tasks", {"title": "Ship a quiet card", "body": "x", "owner": "ana", "private": True})
    for t in (card, hidden):
        post(api, f"tasks/{t['id']}/links", {"url": "https://trello.com/c/AbC123/", "title": "Card"})
    post(api, f"tasks/{other['id']}/links", {"url": "https://trello.com/c/AbC1234", "title": "Another"})
    assert set(tasks_linking(api, "https://trello.com/c/AbC123")) == {card["id"], hidden["id"]}
    assert set(tasks_linking(api, "HTTPS://TRELLO.com/c/abc123/", extra="&brief=true")) == {card["id"], hidden["id"]}
    assert tasks_linking(api, "https://trello.com/c/AbC123", token="cara-test") == [card["id"]]
    # A changes read with the filter: a task linked since comes back, the rest do not.
    cursor = get(api, "tasks?link_url=" + quote("https://trello.com/c/AbC123", safe=""))["cursor"]
    post(api, f"tasks/{other['id']}/links", {"url": "https://trello.com/c/AbC123", "title": "Card"})
    changed = get(api, f"tasks?link_url={quote('https://trello.com/c/AbC123', safe='')}&changed_after={cursor}")
    assert [t["id"] for t in changed["tasks"]] == [other["id"]]
    for bad in ("ftp://trello.com/c/AbC123", "trello.com/c/AbC123", " ", "https://x.example/" + "a" * 2000):
        r = api.get("/api/v2/tasks?link_url=" + quote(bad, safe=""), headers=headers())
        assert r.status_code == 422 and r.json()["error"]["code"] == "link_url", (bad, r.text)
    with api.app.state.store.read() as c:
        plan = " ".join(
            str(row[-1])
            for row in c.execute(
                "EXPLAIN QUERY PLAN SELECT task_id FROM task_links WHERE url COLLATE NOCASE IN (?, ?)", ("a", "a/")
            )
        )
    assert "task_links_url" in plan, plan


def test_a_link_write_answers_the_task_as_the_list_shows_it(api):
    t = post(api, "tasks", {"title": "Ship the card", "body": "x", "owner": "ana"})
    added = post(api, f"tasks/{t['id']}/links", {"url": "https://trello.com/c/AbC123", "title": "Card"})
    [link] = added["links"]
    assert added["task"]["id"] == t["id"] and added["task"]["version"] >= t["version"]
    removed = post(api, f"tasks/{t['id']}/links", {"remove": link["id"]})
    assert removed["links"] == [] and removed["task"]["id"] == t["id"]


def test_the_reads_a_page_repeats_answer_304_while_unchanged(api):
    for path in ("/api/v2/me", "/api/v2/groups", "/api/v2/docs", "/api/v2/notes", "/api/v2/updates"):
        first = api.get(path, headers=headers())
        assert first.status_code == 200 and first.headers.get("etag"), (path, first.text[:200])
        again = api.get(path, headers={**headers(), "If-None-Match": first.headers["etag"]})
        assert again.status_code == 304 and again.content == b"", path
