# pyright: strict
"""Jev's verdicts on pages: one per page version and rubric (docs/dev/pipelines-v3.md "The nine requirement kinds", 3).

A page attached to a page requirement (backend/task_pages.py) is owed a verdict. The Jev step on the Heartbeat (`run`)
judges what is owed through `pipeline_judges.judge_many`, with no write transaction held during the model call, and
records each answer here. The page requirement reads the verdict (`task_requirements._page`); it never asks Jev.

- The key is (file id, version, `rubric_hash`). `rubric_hash` covers the rubric and everything else Jev is shown beside
  the page (the commit a review is for, the release a Validate page is checked against), so a change to any of them is
  a new verdict, and the same page judged the same way is judged once. It also covers how Jev judges under that rubric
  (pipeline_judges.fingerprint: the questions, the shared question set, the bars), so a verdict holds only under the
  check that gave it (task #5994). A pin keeps the key it was attached under; it is read under the key it has now
  (`key_now`), and `recheck` owes a pin whose check changed since one new verdict, on the same queue.
- `verdict` is NULL while owed, then `met`, `not_met` or `unsure` (pipeline_judges' bands), or `failed` when every one
  of TRIES calls failed: a person decides ("Jev couldn't check this").
- A failed call is not a verdict. It counts a try and sets `next_try_at` RETRY_S later.

Every function takes the caller's open write transaction and never commits, except `run` and `recheck`.
"""

import hashlib
import json
import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import sqlite3

Row = dict[str, Any]

VERDICTS = ("met", "not_met", "unsure", "failed")
TRIES = 3  # failed calls before a person decides
RETRY_S = (60, 300, 900)  # wait after the first, second and third failed call


def _h() -> Any:
    from . import hubdb

    return hubdb


def rubric_hash(
    rubric: str, context: Row | None = None, rules: list[str] | None = None, *, questions: str | None = None
) -> str:
    """The key for what a page is judged against: the rubric, the context Jev is shown beside the page (JSON-able,
    key order does not matter), the rules added to the check (Flow's suggested rules), in order, and how Jev judges
    under that rubric now (`questions`: pipeline_judges.fingerprint of it, read when not given; task #5994): a verdict
    holds only under the questions and scoring that gave it."""
    from . import pipeline_judges as PJ

    held: Row = {"rubric": rubric.strip(), "context": context or {}}
    if rules:
        held["rules"] = list(rules)
    held["questions"] = PJ.fingerprint(rubric) if questions is None else questions
    text = json.dumps(held, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def key_now(conn: "sqlite3.Connection", page: Row, requirement: Row | None = None) -> str:
    """The key a pinned page (a `requirement_pages` row) is judged under now: what it was attached against
    (`judged_against`: rubric, context, rules), as the Jev step asks it (`job_of`, the requirement's name for a pin
    that kept no rubric), under the questions and scoring of today (`rubric_hash`). The stored `rubric_hash` is the key
    at attach time, kept as it was; a verdict counts for the pin only under this one, so a check changed since
    (a deploy, the shared question set) owes the pin a new verdict (`recheck`) and an old one, or one still in flight,
    holds nothing. Each rubric's fingerprint is read once a snapshot, and each pin's key once a snapshot: priming a
    build's pages and reading each standing both ask it (task #6168)."""
    from . import read_cache

    against = str(page.get("judged_against") or "{}")
    rubric = _rubric(conn, page, requirement)

    def work_out() -> str:
        judged: Row = json.loads(against)
        return rubric_hash(
            rubric,
            context_now(conn, judged, rubric),
            list(judged.get("rules") or []),
            questions=_fingerprint(conn, rubric),
        )

    return read_cache.value(conn, ("page_key_now", against, rubric), work_out, shared=True)


def context_now(conn: "sqlite3.Connection", judged: Row, rubric: str) -> Row:
    """What a pin is judged against beside its rubric, now: the context it was attached with, and for Tico's QA check
    the recorded reviews by reference as they are now (qa_review_evidence.refs, task #6060), so a QA page attached
    before them, or judged against an older Review page or second review, is judged again. Read once a snapshot."""
    from . import qa_review_evidence as QE
    from . import read_cache

    context: Row = dict(judged.get("context") or {})
    task_id = context.get("task")
    if task_id and QE.judged(rubric):
        context["recorded_reviews"] = read_cache.value(
            conn, ("qa_review_refs", str(task_id)), lambda: QE.refs(conn, str(task_id))
        )
    return context


def _fingerprint(conn: "sqlite3.Connection", rubric: str) -> str:
    """pipeline_judges.fingerprint of a rubric, read once a snapshot: `key_now` and the Jev step's job (`_job`) read the
    same one, so a job is asked under the key its pins wait on."""
    from . import pipeline_judges as PJ
    from . import read_cache

    return read_cache.value(conn, ("judge_fingerprint", rubric), lambda: PJ.fingerprint(rubric), shared=True)


def _rubric(conn: "sqlite3.Connection", page: Row, requirement: Row | None = None) -> str:
    """The rubric a pin is judged by: the one it was attached against (`judged_against`), else its requirement's name, as
    the Jev step asks it (`job_of`)."""
    from . import task_requirements as R

    judged: Row = json.loads(page.get("judged_against") or "{}")
    rubric = str(judged.get("rubric") or "")
    if not rubric:
        found = requirement if requirement is not None else R.get(conn, str(page["requirement_id"]))
        rubric = R.name_of(found) if found else ""
    return rubric


def judged_key(page: Row) -> str:
    """The key a pin was last owed a verdict under, to read its verdict as it was given (a replaced page, a left visit,
    its rounds): the key `recheck` moved it to (`judged_key` in its `judged_against`), else the key it was attached
    under. `rubric_hash` itself stays the attach-time key, for the record. task_requirements.JUDGED_KEY is this in SQL."""
    judged: Row = json.loads(page.get("judged_against") or "{}")
    return str(judged.get("judged_key") or page.get("rubric_hash") or "")


def _one(conn: "sqlite3.Connection", sql: str, args: tuple[Any, ...]) -> Row | None:
    cursor = conn.execute(sql, args)
    found = cursor.fetchone()
    return dict(zip([d[0] for d in cursor.description], found, strict=True)) if found else None


GET_SQL = "SELECT * FROM page_verdicts WHERE file_id=? AND version=? AND rubric_hash=?"


def get(conn: "sqlite3.Connection", file_id: str, version: int, key: str) -> Row | None:
    """The verdict row for a page version and rubric hash, or None when none is owed yet. Kept for the read snapshot
    (read_cache: a write starts it again); `prime` reads many together."""
    from . import read_cache

    values: dict[Any, Any] | None = read_cache.cache(conn)
    cached = (GET_SQL, str(file_id), int(version), str(key))
    if values is not None and cached in values:
        found: Row | None = values[cached]
        return dict(found) if found else None
    found = _one(conn, GET_SQL, (file_id, int(version), key))
    if values is not None:
        values[cached] = dict(found) if found else None
    return found


# `get` of many keys: only the asked (file id, version, rubric hash), each found by the unique key's index, never every
# verdict a page ever had (a page revised often has many).
PRIME_SQL = (
    "SELECT v.* FROM json_each(?) AS k CROSS JOIN page_verdicts AS v WHERE v.file_id = json_extract(k.value, '$[0]') "
    "AND v.version = json_extract(k.value, '$[1]') AND v.rubric_hash = json_extract(k.value, '$[2]')"
)


def prime(conn: "sqlite3.Connection", keys: Iterable[tuple[str, int, str]]) -> None:
    """Read `get` of many (file id, version, rubric hash) in one statement, misses too, for the reads that follow in
    this snapshot. Nothing outside a snapshot."""
    from . import read_cache

    values: dict[Any, Any] | None = read_cache.cache(conn)
    if values is None:
        return
    wanted = {(str(f), int(v), str(k)) for f, v, k in keys}
    wanted = {key for key in wanted if (GET_SQL, *key) not in values}
    if not wanted:
        return
    found: dict[tuple[str, int, str], Row] = {}
    cursor = conn.execute(PRIME_SQL, (json.dumps(sorted(wanted)),))
    names = [d[0] for d in cursor.description]
    for raw in cursor.fetchall():
        row = dict(zip(names, raw, strict=True))
        found[(str(row["file_id"]), int(row["version"]), str(row["rubric_hash"]))] = row
    for key in wanted:
        values.setdefault((GET_SQL, *key), found.get(key))


# Each page's versions Jev passed, with the page requirement each counted for: newest version first, then the newest
# verdict. Only a pass under the key its pin is judged under now (`key_now`) counts: an old pass is never shown as
# passing parts its check gained since. `checks_of` reads one page; `prime_checks` reads many together.
PASSED = (
    "SELECT p.file_id, p.version, p.requirement_id, p.judged_against, v.rubric_hash AS passed_under "
    "FROM requirement_pages p JOIN page_verdicts v ON v.file_id = p.file_id AND v.version = p.version "
    "WHERE p.file_id IN (SELECT value FROM json_each(?)) AND v.verdict='met' ORDER BY p.version DESC, v.updated_at DESC"
)


def _shown(conn: "sqlite3.Connection", page: Row) -> str:
    """The rubric whose parts a pass shows: the one the pin was attached against; for a pin that kept none (from before
    pins kept it), its requirement's rubric, as before."""
    from . import task_requirements as R

    rubric = str(json.loads(page.get("judged_against") or "{}").get("rubric") or "")
    if rubric:
        return rubric
    requirement: Row = R.get(conn, str(page["requirement_id"])) or {}
    settings: Row = requirement.get("settings") or {}
    return str(settings.get("rubric") or "")


def _passed(conn: "sqlite3.Connection", file_ids: list[str]) -> dict[str, list[tuple[int, str]]]:
    """Each page's (version, the rubric its pass was judged by), as PASSED orders them."""
    out: dict[str, list[tuple[int, str]]] = {fid: [] for fid in file_ids}
    if file_ids:
        cursor = conn.execute(PASSED, (json.dumps(file_ids),))
        names = [d[0] for d in cursor.description]
        for found in cursor.fetchall():
            page = dict(zip(names, found, strict=True))
            if key_now(conn, page) == page["passed_under"]:
                out[str(page["file_id"])].append((int(page["version"]), _shown(conn, page)))
    return out


def prime_checks(conn: "sqlite3.Connection", refs: Iterable[object]) -> None:
    """Read what Jev passed on the pages of many `page:<id>[@<version>]` refs together, for the `checks_of` that follow
    in this snapshot (Needs you shows an OK's check rows for each OK on it). Without a read snapshot it reads nothing."""
    from . import read_cache

    values = read_cache.cache(conn)
    if values is None:
        return
    ids = {
        m.group(1) for m in (re.fullmatch(r"page:([A-Za-z0-9_-]+)(?:@[0-9]{1,9})?", str(r or "")) for r in refs) if m
    }
    for fid, found in _passed(conn, sorted(i for i in ids if (PASSED, i) not in values)).items():
        values.setdefault((PASSED, fid), found)


def checks_of(conn: "sqlite3.Connection", file_id: str, version: int | None = None) -> list[str]:
    """The check rows of a page version (its newest, with no version) that Jev passed: one short line per part of the
    check it was judged by (pipeline_judges.CHECKS, `Part.found`). An OK that shows the page lists them under its
    question; [] when no verdict on it passed, or its check is a company's own."""
    from . import pipeline_judges as PJ
    from . import read_cache

    passed = read_cache.value(conn, (PASSED, file_id), lambda: _passed(conn, [file_id])[file_id], shared=True)
    # The rubric the pass was judged by, not the requirement's as it is now: a requirement edited to another check
    # since never shows parts this pass was not asked.
    rubric = next((said for at, said in passed if version is None or at == int(version)), None)
    check = PJ.check_of(rubric) if rubric is not None else None
    return [part.found for part in PJ.CHECKS[check] if part.found] if check else []


def _due(row: Row, now: str) -> str:
    """When an owed row is due once a pin waits on it again: when it would have been without an orphan's wait (run: no
    open task waited on it). That is now, or the end of a failed call's retry wait, which `record` set from its
    `updated_at` (a deferral leaves `updated_at` as it was)."""
    tries = int(row["tries"] or 0)
    due = _h().shift(row["updated_at"], seconds=RETRY_S[min(tries, len(RETRY_S)) - 1]) if tries else now
    return max(due, now)


def owe(conn: "sqlite3.Connection", file_id: str, version: int, key: str) -> Row:
    """The verdict row for a page version and rubric hash, made owed (due now) when there is none. Attaching a page calls
    it, so the Jev step finds the page without reading every requirement."""
    found = get(conn, file_id, version, key)
    H = _h()
    now = H.now()
    if found and found["verdict"] is None:
        due = _due(found, now)
        if str(found["next_try_at"] or "") > due:
            conn.execute("UPDATE page_verdicts SET next_try_at=? WHERE id=?", (due, found["id"]))
            found = get(conn, file_id, version, key)
    if found:
        return found
    conn.execute(
        "INSERT INTO page_verdicts (id, file_id, version, rubric_hash, next_try_at, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (H.new_id(), file_id, int(version), key, now, now, now),
    )
    made = get(conn, file_id, version, key)
    assert made is not None
    return made


def record(conn: "sqlite3.Connection", verdict_id: str, result: Row, *, failed: bool = False) -> Row:
    """Record one Jev call on an owed verdict. `result` is `pipeline_judges.judge_once`'s. With `failed` (the call
    itself failed: no model, an error, over the Decide cap) a try is counted and the verdict stays owed until TRIES,
    then it is `failed`. Otherwise its verdict, p, reason, model and cost are kept. A verdict already given is left as
    it is."""
    H = _h()
    now = H.now()
    row = _one(conn, "SELECT * FROM page_verdicts WHERE id=?", (verdict_id,))
    if row is None:
        raise KeyError(verdict_id)
    if row["verdict"] is not None:
        return row
    cost = float(row["cost_usd"] or 0) + float(result.get("cost_usd") or 0)
    if failed:
        tries = int(row["tries"]) + 1
        gave_up = tries >= TRIES
        conn.execute(
            "UPDATE page_verdicts SET tries=?, last_error=?, cost_usd=?, verdict=?, next_try_at=?, updated_at=? "
            "WHERE id=?",
            (
                tries,
                str(result.get("reason") or "The call failed"),
                cost,
                "failed" if gave_up else None,
                None if gave_up else H.shift(now, seconds=RETRY_S[min(tries, len(RETRY_S)) - 1]),
                now,
                verdict_id,
            ),
        )
    else:
        verdict = str(result.get("verdict") or "unsure")
        if verdict not in VERDICTS[:3]:
            verdict = "unsure"
        conn.execute(
            "UPDATE page_verdicts SET verdict=?, p=?, reasons=?, model=?, cost_usd=?, tries=tries+1, next_try_at=NULL, "
            "updated_at=? WHERE id=?",
            (verdict, result.get("p"), str(result.get("reason") or ""), result.get("model"), cost, now, verdict_id),
        )
    out = _one(conn, "SELECT * FROM page_verdicts WHERE id=?", (verdict_id,))
    assert out is not None
    return out


def owed(conn: "sqlite3.Connection", now: str, limit: int = 20) -> list[Row]:
    """The verdicts still owed whose next try is due, oldest first."""
    cursor = conn.execute(
        "SELECT * FROM page_verdicts WHERE verdict IS NULL AND (next_try_at IS NULL OR next_try_at <= ?) "
        "ORDER BY created_at, id LIMIT ?",
        (now, int(limit)),
    )
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, found, strict=True)) for found in cursor.fetchall()]


# The pages of one version still counted on an open visit: those whose key is now (`key_now`) one verdict's wait on it,
# what the Jev step judges and then nudges.
WAITING_SQL = (
    "SELECT p.*, v.task_id FROM requirement_pages p JOIN visits v ON v.id = p.visit_id AND v.left_at IS NULL "
    "WHERE p.file_id=? AND p.version=? AND p.replaced_at IS NULL ORDER BY p.created_at, p.id"
)
ORPHAN_WAIT_H = 24  # a verdict no open task waits on is looked at again after this long, not judged
BATCH = 5  # verdicts a Heartbeat beat judges at most: each is a model call, and the beat runs every few seconds


def _waiting(conn: "sqlite3.Connection", row: Row) -> list[Row]:
    """The active pages that wait on this verdict: pinned at its version and judged under its key now. A verdict owed
    under a key no pin has any more (its check changed while it was owed or in flight) has none: it is put off as an
    orphan, and when given it nudges nobody."""
    cursor = conn.execute(WAITING_SQL, (row["file_id"], int(row["version"])))
    names = [d[0] for d in cursor.description]
    pages = [dict(zip(names, found, strict=True)) for found in cursor.fetchall()]
    return [page for page in pages if key_now(conn, page) == row["rubric_hash"]]


# The pages pinned on open visits, for `recheck`: few (one a page requirement of each open task), read by the open visits'
# index.
ACTIVE_SQL = (
    "SELECT p.* FROM visits v JOIN requirement_pages p ON p.visit_id = v.id WHERE v.left_at IS NULL "
    "AND p.replaced_at IS NULL ORDER BY p.created_at, p.id"
)


def stale(conn: "sqlite3.Connection") -> list[tuple[str, str, int, str]]:
    """The active pins whose key now (`key_now`) is not the one they were last owed a verdict under (`judged_key`), has
    no verdict row, or has one still owed but put off as an orphan (`_due`): (pin id, file id, version, key now). A pin
    attached under today's check is none of these; these are the pins whose check changed since (a deploy, the shared
    question set, a change and its rollback, even one between the Jev step's orphan write and its recheck), and pins
    from before the key held the questions."""
    now = _h().now()
    cursor = conn.execute(ACTIVE_SQL)
    names = [d[0] for d in cursor.description]
    pins = [dict(zip(names, found, strict=True)) for found in cursor.fetchall()]
    keyed = [(page, key_now(conn, page)) for page in pins]
    prime(conn, {(str(page["file_id"]), int(page["version"]), key): None for page, key in keyed})
    out: list[tuple[str, str, int, str]] = []
    for page, key in keyed:
        row = get(conn, str(page["file_id"]), int(page["version"]), key)
        put_off = row is not None and row["verdict"] is None and str(row["next_try_at"] or "") > _due(row, now)
        if judged_key(page) != key or row is None or put_off:
            out.append((str(page["id"]), str(page["file_id"]), int(page["version"]), key))
    return out


def recheck(store: Any) -> int:
    """For each pin `stale` finds, in one short write that reads them again: mark the key it is now owed under
    (`judged_key`, read by JUDGED_KEY) and `owe` that key's verdict, once a key however many pins share it. `owe` makes a
    new row due now, and makes a row still owed under that key due again (one put off as an orphan while its check was
    changed, then rolled back), keeping a failed call's back-off; a verdict already given under it is reused, and its
    tasks are nudged as when it was given (`_nudge`: given while they waited on another key, it moved none of them).
    The Jev step judges the rest on its own queue (`owed`, BATCH a beat, RETRY_S). `run` calls it when its read found
    any, so nothing is written when nothing changed. Returns how many keys were owed."""
    with store.transaction() as c:
        found = stale(c)
        keys: dict[tuple[str, int, str], None] = {}
        for pin, file_id, version, key in found:
            page = _one(c, "SELECT rubric_hash, judged_against FROM requirement_pages WHERE id=?", (pin,)) or {}
            judged: Row = json.loads(page.get("judged_against") or "{}")
            # Every key the pin was owed under before this one (`judged_keys`): a Review passed under one of them is
            # still the review of its commit (task_requirements.REVIEWED_SQL), whatever it is owed under next.
            was = judged_key(page)
            before = [str(k) for k in judged.get("judged_keys") or []]
            judged["judged_keys"] = before + ([was] if was and was != key and was not in before else [])
            judged["judged_key"] = key
            c.execute("UPDATE requirement_pages SET judged_against=? WHERE id=?", (json.dumps(judged), pin))
            keys.setdefault((file_id, version, key), None)
        for key in keys:
            row = owe(c, *key)
            if row["verdict"] is not None:
                _nudge(c, row, _waiting(c, row))
    return len(keys)


def _job(conn: "sqlite3.Connection", row: Row, page: Row) -> tuple[Row, Row]:
    """What Jev is asked for one owed verdict: the requirement (name, rubric, the pipeline's goal) and the attachment
    (the page's text at its version, the task's title and spec, the context it is judged against)."""
    from . import pipeline_judges as PJ
    from . import task_engine as E
    from . import task_requirements as R

    requirement = R.get(conn, page["requirement_id"]) or {"id": page["requirement_id"], "kind": "page"}
    task = E.task(conn, page["task_id"]) or {}
    task["request"] = _h().task_request_text(conn, page["task_id"]) if task else ""
    judged: Row = json.loads(page.get("judged_against") or "{}")
    version = _one(
        conn,
        "SELECT v.mime, v.digest, v.size, f.title FROM bot_file_versions v JOIN bot_files f ON f.id = v.file_id "
        "WHERE v.file_id=? AND v.version=?",
        (row["file_id"], int(row["version"])),
    )
    text, cut = (
        PJ.text_of(conn, {"mime": version["mime"], "blob_digest": version["digest"], "blob_size": version["size"]})
        if version
        else (None, False)
    )
    rubric = _rubric(conn, page, requirement)
    fingerprint = _fingerprint(conn, rubric)
    # Jev reads the recorded reviews themselves beside a QA page (task #6060); the key holds them by reference.
    context = context_now(conn, judged, rubric)
    if "recorded_reviews" in context:
        from . import qa_review_evidence as QE

        judged = {**judged, "context": {**context, "recorded_reviews": QE.shown(conn, str(page["task_id"]))}}
    links = conn.execute(
        "SELECT repo, number, detail FROM task_links WHERE task_id=? AND kind='pr' AND repo IS NOT NULL "
        "AND number IS NOT NULL ORDER BY created_at, id",
        (page["task_id"],),
    ).fetchall()
    return job_of(
        {**requirement, "name": R.name_of(requirement)},
        task,
        {"file_id": row["file_id"], "version": row["version"], "digest": (version or {}).get("digest") or ""},
        text,
        cut,
        judged,
        # The work's repo, PR and PR author, as an attachment is judged with (pipeline_judges.pr_work), when the task
        # links one PR. With more, each PR and its newest commit are in the context's `heads`.
        {"repo": links[0][0], "number": links[0][1], "detail": links[0][2]} if len(links) == 1 else None,
        fingerprint,
    )


def job_of(
    requirement: Row,
    task: Row,
    page: Row,
    text: str | None,
    cut: bool,
    judged: Row,
    link: Row | None = None,
    fingerprint: str | None = None,
) -> tuple[Row, Row]:
    """`_job` with nothing read: the requirement (its id and name), the task (title, request, version, pipeline), the page
    (file_id, version, digest), its text and whether it was cut, what it is judged against (`judged_against`: the
    rubric and the context), and the task's PR link (repo, number, detail) when it links one. The eval
    (evals/pipeline_judge) builds its page cases through this, so the judge is shown there exactly what it is shown
    here."""
    from . import pipeline_judges as PJ

    pipeline: Row = task.get("pipeline") or {}
    asked: Row = {
        "id": requirement["id"],
        "name": requirement.get("name") or "",
        "rubric": judged.get("rubric") or requirement.get("name") or "",
        "goal": pipeline.get("goal") or "",
        "pipeline_id": task.get("pipeline_id"),
        # The rules added to the check when the page was attached (task_pages.judged_against): each one more part.
        **({"rules": list(judged["rules"])} if judged.get("rules") else {}),
        # The questions and scoring the verdict is keyed under (pipeline_judges.fingerprint): the judge answers moved
        # instead of judging when the set it is about to ask is another (a registry reload since this was read).
        **({"fingerprint": fingerprint} if fingerprint else {}),
    }
    ref = f"page:{page['file_id']}@{page['version']}"
    attachment: Row = {
        "id": ref,
        "source": ref,
        "file_version": int(page["version"]),
        "digest": page.get("digest") or "",
        "text": text,
        "truncated": cut,
        "task_title": task.get("title") or "",
        "task_spec": task.get("request") or "",  # what was asked: the task's first message
        "task_work_version": task.get("version") or 0,
        # The page is made for the work as it is now: without this Jev is shown evidence for version 0 of work at
        # version N, and hedges on a page that is right (live rc.4, Nov 11).
        "work_version": int(task.get("version") or 0),
        # The page is pinned (file and version), and what it is judged against (the rubric, the task, the heads, the
        # release) is in its rubric_hash: a change to any of them is another verdict. The task's own version moves on
        # with every edit and says nothing about this page, so a page is never out of date by it.
        "older_evidence_ok": True,
        "context": judged.get("context") or {},
        **(PJ.pr_work(link) if link else {}),
    }
    return asked, attachment


def _nudge(conn: "sqlite3.Connection", verdict: Row, pages: list[Row]) -> None:
    """After a verdict: a history line on each task whose page it is, then the task moves on if that was the last thing
    it needed, else its ladder starts again. Jev's send back wakes a bot owner with the reasons."""
    from . import task_engine as E
    from . import task_requirements as R
    from . import task_wakes

    said = str(verdict["verdict"])
    reasons = " ".join(str(verdict.get("reasons") or verdict.get("last_error") or "").split())
    for page in pages:
        task_id = str(page["task_id"])
        requirement = R.get(conn, page["requirement_id"]) or {"kind": "page"}
        # On a page a person OKs, the task page shows Jev's line only when a part is missing (task #351).
        quiet = said != "not_met" and bool(R.named(requirement) or R.people_only(requirement))
        E._event(  # pyright: ignore[reportPrivateUsage]
            conn,
            task_id,
            E.SYSTEM,
            "jev_verdict",
            None,
            said,
            None if quiet else (reasons or None),
            {"requirement": page["requirement_id"], "file_id": page["file_id"], "version": page["version"]},
        )
        if E.advance(conn, task_id) is not None:
            continue
        E.changed(conn, task_id, E.SYSTEM)
        if said == "not_met" and R.jev_gates(requirement):
            line = (
                f'Decision model sent back "{R.name_of(requirement)}": {reasons}'
                if reasons
                else (f'Decision model sent back "{R.name_of(requirement)}"')
            )
            E.tell_owner(conn, task_id, line, f"jev:{verdict['id']}")
        elif said in ("unsure", "failed"):
            # Once per page version: a second unsure of the same version (judged again) wakes nobody new.
            _unsure_wake(conn, task_id, page, f"jev:{page['file_id']}@{page['version']}")
        # Jev has looked at a page a person OKs: commits since the reviews are a bot's to review first.
        task_wakes.review_new(conn, task_id)


def _unsure_wake(conn: "sqlite3.Connection", task_id: str, page: Row, what: str) -> None:
    """Jev unsure on a stage a bot holds is the manager bot's to look at once (task_requirements._unsure_to_bots): wake
    it with Jev's line naming the part. The page's own bot is not woken. A person's turn wakes nobody."""
    from . import task_engine as E
    from . import task_requirements as R
    from . import task_wakes

    row = E.task(conn, task_id)
    requirement = R.get(conn, page["requirement_id"])
    if not row or not requirement or row["status"] != "open" or row.get("snooze"):
        return
    answer = R.newest_answers(conn, row["visit"]["id"]).get(requirement["id"])
    standing = R.standing(conn, row, requirement, answer)
    name = R.name_of(requirement)
    if standing.state == R.WAITING and standing.line.startswith(R.DECIDE) and standing.on:
        model_action = "could not check" if "Decision model couldn't check" in standing.line else "is unsure of"
        lead = f'The decision model {model_action} "{name}": you decide it, as the pipeline\'s manager.'
        task_wakes.add(
            conn,
            row,
            standing.on,
            row["visit"],
            task_wakes.body(conn, row, lead, to=standing.on),
            wake_key=f"{row['id']}:{row['visit']['id']}:{what}",
        )


def run(store: Any, now: str | None = None) -> int:
    """The Jev step on the Heartbeat: read what is `owed` in a short read, judge them with no transaction held
    (pipeline_judges.judge_many: a page owed for several requirements read once, small pages sharing a call; Decide's
    cap checked), then `record` each in its own short write and nudge its tasks
    (task_engine.advance, else changed). A verdict no open task waits on any more is put off ORPHAN_WAIT_H, not judged.
    The same read finds pins whose check changed since they were judged (`stale`); they are owed (`recheck`) and judged
    from the next beat. Returns how many verdicts it gave."""
    from . import pipeline_judges as PJ

    H = _h()
    now = str(now or H.now())
    jobs: list[tuple[Row, Row, Row]] = []
    orphans: list[Row] = []
    # One snapshot, so `key_now` and each job read the questions' fingerprint once (read_cache) and agree.
    with store.read_transaction() as c:
        rechecks = stale(c)
        for row in owed(c, now, BATCH):
            pages = _waiting(c, row)
            if not pages:
                orphans.append(row)
                continue
            asked, attachment = _job(c, row, pages[0])
            jobs.append((row, asked, attachment))
    if orphans:
        with store.transaction() as c:
            later = H.shift(now, hours=ORPHAN_WAIT_H)
            for row in orphans:
                if _waiting(c, row):
                    continue  # attached again since the read: still due
                c.execute("UPDATE page_verdicts SET next_try_at=? WHERE id=? AND verdict IS NULL", (later, row["id"]))
    if rechecks:
        recheck(store)  # pins whose check changed since they were judged: owed now, judged from the next beat
    given = 0
    # One page owed against several requirements is read once, and small pages share a call (PJ.judge_many).
    results = PJ.judge_many(store, [(asked, attachment) for _row, asked, attachment in jobs])
    for (row, _asked, _attachment), result in zip(jobs, results, strict=True):
        with store.transaction() as c:
            again = _one(c, "SELECT verdict FROM page_verdicts WHERE id=?", (row["id"],))
            if not again or again["verdict"] is not None:
                continue  # given meanwhile: nothing to record or nudge
            if result.get("moved"):
                continue  # asked under questions the row is not keyed by: still owed, `recheck` owes the new key
            saved = record(c, str(row["id"]), result, failed=bool(result.get("failed")))
            if saved["verdict"] is None:
                continue
            given += 1
            _nudge(c, saved, _waiting(c, saved))
    return given
