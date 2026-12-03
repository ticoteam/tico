"""The hot reads every open page polls take the same statements however many rows they answer about. Each is measured
on a small company (3 bots, tasks, asks, threads or budgets) and again after it grows to 12; a read that went back to
one statement (or a few) per row grows by at least 9 and fails, with the route and the pattern to use instead.

Statements are counted on every connection the store lends the request (helpers/task_privacy_reads.traced), from cold
roster and row caches, after one warm-up read (a connection's table checks), and only the request's own
(helpers/statement_scope): the app's background threads are not counted. Fictional company only (Acme)."""

import json
import re
from collections import Counter
from typing import Any

from backend import bot_settings as BS
from backend import hubdb as HD
from backend.modules.finance.finance import actions as FA
from backend.privacy_index import ReadIndex
from backend.store import H
from backend.tests.helpers import engine as X
from backend.tests.helpers.api import get, headers
from backend.tests.helpers.bot_list_reads import BASE
from backend.tests.helpers.finance_fixtures import AT, OWNER, account, act, spend
from backend.tests.helpers.sql import query
from backend.tests.helpers.task_privacy_reads import traced

SMALL, LARGE = 3, 12


def _cold(api: Any) -> None:
    store = api.app.state.store
    store.roster_rows = {}
    store.row_cache = type(store.row_cache)()


def traced_get(api: Any, path: str, token: str = "ana-test") -> tuple[Any, list[str]]:
    """The answer to GET /api/v2/`path` and the statements it ran, from cold caches after one warm-up read."""
    _cold(api)
    get(api, path, token)
    _cold(api)
    return traced(api, lambda: get(api, path, token))


def statements(api: Any, path: str, token: str = "ana-test") -> tuple[Any, int]:
    answer, ran = traced_get(api, path, token)
    return answer, len(ran)


def grows(route: str, few: int, many: int, bound: int, instead: str) -> None:
    assert many - few <= bound, (
        f"O(1) hot-read scaling: {route} took {many} statements with {LARGE} rows against {few} with {SMALL} "
        f"(+{many - few}, at most +{bound} allowed): a read runs once per row again. {instead}"
    )


def _bots(api: Any, count: int) -> list[str]:
    """`count` bots of Ana's beyond the company's own, each with an open task and a status line."""
    slugs = [f"helper-{n:02d}" for n in range(count)]
    with api.app.state.store.transaction() as c:
        new = [s for s in slugs if not c.execute("SELECT 1 FROM bot_config WHERE bot=?", (s,)).fetchone()]
        roster = {slug: {"name": slug, "runtime": "fake", "status": "active"} for slug in (*BASE, *slugs)}
        H.sync_registry(
            c, roster, {"people": [{"id": p, "email": p + "@acme.example"} for p in ("ana", "ben", "cara")]}
        )
        for slug in new:
            c.execute("INSERT INTO bot_config(bot,team,owner_id) VALUES(?,?,?)", (slug, None, "ana"))
            BS.write(c, slug, roster[slug])
            task = H.task_create(c, "human:ana", f"Work for {slug}", "Do it.", "bot:" + slug, lint=False)
            H.status_set(c, "bot:" + slug, slug, state="idle", focus="Working", task_id=task["id"])
    return slugs


SETTINGS = "bots?fields=id,slug,display_name,state,owner_id,bot_owners"


def test_the_bot_lists_take_the_same_statements_for_12_bots_as_for_3(api):
    measured = {}
    for count in (SMALL, LARGE):
        _bots(api, count)
        settings, slim = statements(api, SETTINGS)
        full, whole = statements(api, "bots")
        assert sum(1 for b in full if b["slug"].startswith("helper-")) == count
        assert len(settings) == len(full)
        measured[count] = (slim, whole)
    grows(
        f"GET /api/v2/{SETTINGS} (Settings' thin list)",
        measured[SMALL][0],
        measured[LARGE][0],
        2,
        "Build only the named fields from rows read once for every bot (org_routes fields=): no profile, wake or "
        "owner list per bot.",
    )
    grows(
        "GET /api/v2/bots",
        measured[SMALL][1],
        measured[LARGE][1],
        4,
        "Read each kind of row (open tasks, status, control, goals) once for all bots (views' batched bot reads).",
    )


def _tasks(api: Any, count: int) -> None:
    with api.app.state.store.transaction() as c:
        have = c.execute("SELECT COUNT(*) FROM tasks WHERE title LIKE 'Check backup %'").fetchone()[0]
        for n in range(have, count):
            H.task_create(c, "human:ana", f"Check backup {n}", "Please.", "bot:ops", lint=False)


def test_a_brief_task_list_takes_the_same_statements_for_12_tasks_and_a_304_reads_no_task(api, monkeypatch):
    measured = {}
    path = "tasks?brief=1&status=open"
    for count in (SMALL, LARGE):
        _tasks(api, count)
        board, measured[count] = statements(api, path)
        assert sum(1 for t in board["tasks"] if t["title"].startswith("Check backup ")) == count
    grows(
        "GET /api/v2/tasks?brief=1",
        measured[SMALL],
        measured[LARGE],
        2,
        "Read the page's rows, links and stages in one statement each for the whole page (task_reads' brief rows).",
    )
    first = api.get("/api/v2/" + path, headers=headers())
    reads: list[int] = []
    real = HD.tasks
    monkeypatch.setattr(HD, "tasks", lambda *a, **kw: reads.append(1) or real(*a, **kw))
    again = api.get("/api/v2/" + path, headers={**headers(), "If-None-Match": first.headers["etag"]})
    assert again.status_code == 304, again.status_code
    assert reads == [], (
        "O(1) hot-read scaling: an unchanged GET /api/v2/tasks?brief=1 with its ETag read task rows "
        f"({len(reads)} H.tasks calls) before answering 304. Check the tag's fast prefix (the change marks a listed "
        "row moves with) first and answer 304 before any row is read."
    )


def _asks(api: Any, count: int) -> None:
    """`count` asks waiting on Ana, each from the finance bot on a task of its own."""
    with api.app.state.store.transaction() as c:
        have = c.execute("SELECT COUNT(*) FROM tasks WHERE title LIKE 'Approve spend %'").fetchone()[0]
        for n in range(have, count):
            made = H.task_create(c, "human:ana", f"Approve spend {n}", "Q4.", "bot:finance", lint=False)
            H.task_ask(
                c,
                "bot:finance",
                made["id"],
                "human:ana",
                f"Spend ${n},000?",
                kind="ok",
                shows=X.shown(c),
                seen_version=made["version"],
            )


def test_needs_you_and_its_count_take_the_same_statements_for_12_asks_as_for_3(api):
    measured = {}
    for count in (SMALL, LARGE):
        _asks(api, count)
        counted, few = statements(api, "needs-you?count=true")
        listed, whole = statements(api, "needs-you")
        assert counted["count"] == listed["count"] >= count
        measured[count] = (few, whole)
    grows(
        "GET /api/v2/needs-you?count=true",
        measured[SMALL][0],
        measured[LARGE][0],
        2,
        "Count from the candidate tasks read together (views_needs' count path, waiting_on.needs over the batch).",
    )
    grows(
        "GET /api/v2/needs-you",
        measured[SMALL][1],
        measured[LARGE][1],
        3,
        "Read each item's task, asks and shown rows for the whole list at once (views.needs_shown's batched reads).",
    )


def _threads(api: Any, count: int) -> None:
    """`count` members threads Ana started with Ben and Cara, each with a message Ben has not read."""
    have = len(get(api, "threads/catch-up/count", "ben-test")["ids"])
    for n in range(have, count):
        response = api.post(
            "/api/v2/threads",
            json={"title": f"Numbers {n}", "audience": "members", "members": ["human:ben", "human:cara"]},
            headers=headers("ana-test"),
        )
        assert response.status_code == 200, response.text
        said = api.post(
            f"/api/v2/threads/{response.json()['id']}/messages",
            json={"text": "Numbers are in the sheet"},
            headers=headers("ana-test"),
        )
        assert said.status_code == 200, said.text


def test_catch_ups_count_takes_the_same_statements_for_12_threads_as_for_3(api):
    measured = {}
    for count in (SMALL, LARGE):
        _threads(api, count)
        badge, measured[count] = statements(api, "threads/catch-up/count", "ben-test")
        assert badge["count"] == count
    grows(
        "GET /api/v2/threads/catch-up/count",
        measured[SMALL],
        measured[LARGE],
        2,
        "Walk the roots in batches (thread_rail.CATCH_UP_BATCH) reading each batch's rows, marks and revivals "
        "together; never a root at a time.",
    )


def _teams(api: Any) -> None:
    """Twelve teams on the org chart, one for each budget the test adds."""
    with api.app.state.store.transaction() as c:
        row = c.execute("SELECT value FROM registry_metadata WHERE key='people'").fetchone()
        people = json.loads(row[0]) if row else {}
        people["org_groups"] = {f"team-{n}": {"name": f"Team {n}"} for n in range(LARGE)}
        c.execute("INSERT OR REPLACE INTO registry_metadata(key, value) VALUES('people', ?)", (json.dumps(people),))
        assert FA.ensure_setup(c, api.app.state.store.settings.owner_email)
        made = act(c, OWNER, "budget_create", {"name": "Tools", "account_id": account(c, "6100"), "amount": 10**8})
        assert made.status == "committed", made


def _budgets(api: Any, count: int) -> None:
    """`count` budgets of Ana's on software, each its own team's, with that team's spend posted to it."""
    with api.app.state.store.transaction() as c:
        have = c.execute("SELECT COUNT(*) FROM fin_budgets WHERE name LIKE 'Tools %'").fetchone()[0]
        parent = c.execute("SELECT id FROM fin_budgets WHERE name='Tools'").fetchone()[0]
        for n in range(have, count):
            made = act(
                c,
                OWNER,
                "budget_create",
                {
                    "name": f"Tools {n}",
                    "account_id": account(c, "6100"),
                    "amount": 10**6,
                    "team": f"team-{n}",
                    "parent_id": parent,
                },
            )
            assert made.status == "committed", made
            spend(c, "6100", 1_000 + n, day=AT[:10], team=f"team-{n}")


# The two reads a budget of its own takes, keyed by it: its open holds and its own team's spend on its line. Every other
# read (versions, allocations, cards, the period's rollups other budgets share) is one statement for all of them.
PER_BUDGET = ("SELECT COALESCE(SUM(CASE WHEN status=", "SELECT COALESCE(SUM(amount), ?) FROM fin_rollups WHERE ")


def _shapes(ran: list[str]) -> Counter[str]:
    """Each statement with its values and IN lists taken out, counted."""
    out: Counter[str] = Counter()
    for sql in ran:
        text = re.sub(r"'(?:[^']|'')*'|\b\d+\b|\?", "?", " ".join(sql.split()))
        out[re.sub(r"IN \((?:\?,?\s*)+\)", "IN (...)", text)] += 1
    return out


def test_the_finance_brief_and_budgets_read_once_for_all_budgets_but_their_own_keyed_sums(api):
    _teams(api)
    measured: dict[tuple[int, str], Counter[str]] = {}
    for count in (SMALL, LARGE):
        _budgets(api, count)
        for path in ("finance/budgets", "finance/brief"):
            answer, ran = traced_get(api, path)
            if path == "finance/budgets":
                assert sum(1 for b in answer["budgets"] if b["name"].startswith("Tools ")) == count
            measured[(count, path)] = _shapes(ran)
    for path, route, instead in (
        (
            "finance/budgets",
            "GET /api/v2/finance/budgets (reads.budgets)",
            "Share one budget read memo (budgeting.shared_reads) between the viewer's budgets: versions, allocations, "
            "cards and the ledger rollups a period needs are read once for all of them.",
        ),
        (
            "finance/brief",
            "GET /api/v2/finance/brief",
            "Give every read the brief makes one Ctx at the brief's time (brief.shared) and the budgets one memo "
            "(budgeting.shared_reads).",
        ),
    ):
        few, many = measured[(SMALL, path)], measured[(LARGE, path)]
        grown = {shape: many[shape] - few[shape] for shape in many if many[shape] > few[shape]}
        shared = {shape: n for shape, n in grown.items() if not shape.startswith(PER_BUDGET)}
        keyed = {shape: n for shape, n in grown.items() if shape.startswith(PER_BUDGET)}
        assert not shared and all(n <= LARGE - SMALL for n in keyed.values()), (
            f"O(1) hot-read scaling: {route} with {LARGE} budgets against {SMALL} ran these reads once per budget "
            f"again: {shared or keyed}. Only a budget's own keyed sums (its holds, its team's spend) may grow, one "
            f"each a budget. {instead}"
        )


def test_a_one_event_sql_query_checks_its_target_by_key_not_the_whole_tag_history(api, monkeypatch):
    with api.app.state.store.transaction() as c:
        for n in range(LARGE):
            tag = f"tag-{n}"
            c.execute(
                "INSERT INTO tags(id,key,label,created_at,updated_at) VALUES(?,?,?,?,?)",
                (tag, tag, tag, H.now(), H.now()),
            )
            c.execute(
                "INSERT INTO events(id,created_at,actor,action,target,detail) VALUES(?,?,'human:ana','tag.attach',?,?)",
                (H.new_id(), H.now(), tag, '{"task_id": "none"}'),
            )
        event = H.new_id()
        c.execute(
            "INSERT INTO events(id,created_at,actor,action,target,detail) VALUES(?,?,'human:ana','fixture.note',?,'{}')",
            (event, H.now(), "tag-0"),
        )
    checked, whole = [], []
    real_event, real_tags = ReadIndex.event, ReadIndex.tags
    monkeypatch.setattr(ReadIndex, "event", lambda self, *a: checked.append(a[0]) or real_event(self, *a))
    monkeypatch.setattr(ReadIndex, "tags", lambda self: whole.append(1) or real_tags(self))
    answer = query(api, f"SELECT id, action FROM events WHERE id='{event}'", token="ana-test")
    assert answer["rows"] == [[event, "fixture.note"]], answer
    assert checked == ["tag-0"], checked
    assert whole == [], (
        "O(1) hot-read scaling: POST /api/v2/sql for one event read the whole tag history (ReadIndex.tags: every "
        "task_tags row and every tag.attach event). Check an event's target by key (ReadIndex.tag_links: task_tags "
        "WHERE tag_id=?, events_tag_attach WHERE target=?) while few tags are asked about."
    )
