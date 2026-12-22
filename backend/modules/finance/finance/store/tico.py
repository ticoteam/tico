"""What Finance reads from and calls in the rest of Tico, typed at the border: the roster and org chart, the install
owner, the audit log and OKs. Every function takes the caller's connection."""

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast

from ..... import hubdb as _hubdb
from ..... import task_asks as _task_asks
from ..core.org import Org, Team

# Tico's own modules are untyped: Finance reaches them only through this file, typed at each call.
_H: Any = _hubdb
_A: Any = _task_asks

Row = Mapping[str, Any]
Refused: type[Exception] = _H.Refused


def new_id() -> str:
    return str(_H.new_id())


def now() -> str:
    return str(_H.now())


def shift(at: str, days: int) -> str:
    return str(_H.shift(at, days=days))


def _metadata(c: sqlite3.Connection, key: str) -> Any:
    row = c.execute("SELECT value FROM registry_metadata WHERE key=?", (key,)).fetchone()
    try:
        return json.loads(row[0]) if row else None
    except (TypeError, ValueError):
        return None


def _owner_email(c: sqlite3.Connection) -> str:
    """The stored owner record's email, in lower case."""
    stored = _metadata(c, "owner")
    return str(cast(dict[str, Any], stored).get("email") or "").strip().lower() if isinstance(stored, dict) else ""


def owner_person(c: sqlite3.Connection, fallback: str = "") -> str:
    """The install owner as `human:<id>`: the stored owner record's person, else `fallback` (the person Finance was
    set up for). Admins are not owners."""
    email = _owner_email(c)
    if email:
        row = c.execute("SELECT id FROM humans WHERE lower(email)=?", (email,)).fetchone()
        if row:
            return "human:" + str(row[0])
    return fallback


def person_email(c: sqlite3.Connection, actor: str) -> str:
    """A teammate's email in lower case: their humans row, else their line on the people roster. A bot has none."""
    from ..... import people

    P: Any = people
    if not actor.startswith("human:"):
        return ""
    ident = actor.partition(":")[2]
    row = c.execute("SELECT email FROM humans WHERE id=?", (ident,)).fetchone()
    email = str(row[0] or "").strip() if row else ""
    if not email:
        doc = _metadata(c, "people")
        roster = cast(dict[str, Any], P.load(doc if isinstance(doc, dict) else {"people": []}))
        for person in cast(list[dict[str, Any]], roster.get("people") or []):
            if str(person.get("id") or "") == ident:
                email = str(person.get("email") or "").strip()
                break
    return email.lower()


def _actor(value: str, bots: set[str]) -> str:
    """A reports-to or lead reference as an actor: `bot:x`/`human:x` kept, `person:x` is a human, a bare bot id
    is that bot, anything else a person id."""
    text = str(value or "").strip()
    if not text:
        return ""
    kind, _, ident = text.partition(":")
    if ident and kind in ("bot", "human"):
        return text
    if ident and kind == "person":
        return "human:" + ident
    return "bot:" + text if text in bots else "human:" + text


def org(c: sqlite3.Connection, owner: str) -> Org:
    """The org chart now: groups with their leads, who is in which group, and who reports to whom. Archived bots are
    off it."""
    from ..... import groups, people, read_cache, row_clock

    G: Any = groups
    P: Any = people
    RC: Any = read_cache
    RCL: Any = row_clock
    doc = _metadata(c, "people")
    roster = cast(dict[str, Any], P.load(doc if isinstance(doc, dict) else {"people": []}))
    configs: dict[str, dict[str, Any]] = {}
    archived = {str(r["id"]) for r in RC.rows(c, RCL.BOTS) if r["state"] == "archived"}
    for row in RC.configs(c):
        if str(row["bot"]) in archived:
            continue
        try:
            config = json.loads(row["config"] or "{}")
        except ValueError:
            config = {}
        config = cast(dict[str, Any], config) if isinstance(config, dict) else {}
        config["reports_to"] = row["reports_to"] or config.get("reports_to") or ""
        configs[str(row["bot"])] = config
    slugs = set(configs)
    groups = cast(dict[str, dict[str, Any]], roster.get("org_groups") or {})
    teams: dict[str, Team] = {}
    for gid, group in groups.items():
        lead = str(G.lead_of(gid, roster, configs) or "")
        teams[gid] = Team(
            id=gid, name=str(group.get("name") or gid), parent=str(group.get("parent") or ""), lead=_actor(lead, slugs)
        )
    team_of: dict[str, str] = {}
    reports: dict[str, str] = {}
    humans: set[str] = set()
    for person in cast(list[dict[str, Any]], roster.get("people") or []):
        actor = "human:" + str(person.get("id") or "")
        humans.add(actor)
        if person.get("hidden"):  # left the company (access.leave): on no team and reporting to no one (spec 7.5)
            continue
        if person.get("team") in teams:
            team_of[actor] = str(person["team"])
        if person.get("reports_to"):
            reports[actor] = _actor(str(person["reports_to"]), slugs)
    for row in c.execute("SELECT id FROM humans"):
        humans.add("human:" + str(row[0]))
    for slug, config in configs.items():
        actor = "bot:" + slug
        team = str(P.team_of(slug, configs, roster) or "")
        if team in teams:
            team_of[actor] = team
        if config.get("reports_to"):
            reports[actor] = _actor(str(config["reports_to"]), slugs)
    return Org(
        owner=owner,
        teams=teams,
        team_of=team_of,
        reports_to=reports,
        humans=frozenset(humans),
        bots=frozenset("bot:" + s for s in slugs),
    )


def bot_id(c: sqlite3.Connection, ref: str) -> str:
    """The id of the bot `ref` names by its id or by its slug ("" when none). A slug may differ from its id (a custom
    bot, a renamed one); no slug can name another bot's id, so at most one bot matches."""
    row = c.execute("SELECT id FROM bots WHERE id=? OR slug=? LIMIT 1", (ref, ref)).fetchone()
    return str(row[0]) if row is not None else ""


def teammate(c: sqlite3.Connection, ref: str) -> str:
    """The teammate a person or client named, as the org chart keys it: `bot:<slug>` becomes `bot:<id>` (a custom or
    renamed bot's slug is not its id); a bot id, a person, or a name no bot has stays as given. Every Finance input
    that names a teammate goes through this before it is checked against the org chart."""
    ref = str(ref or "").strip()
    if ref.startswith("bot:"):
        found = bot_id(c, ref[4:])
        if found:
            return "bot:" + found
    return ref


def audit(c: sqlite3.Connection, actor: str, action: str, target: str, detail: Mapping[str, object]) -> None:
    """The `events` row every Finance write leaves, in the same transaction."""
    _H.event(c, actor, action, target, dict(detail))


# The task's public opening: its chat may reach more readers than the OK's parties, so it never says what the action is.
OK_LINE = "OK this in Finance? It is done once you OK it."


# The most of a plan's words an ask's line carries; the bound preview (the OK's content) keeps the whole action.
LINE_WORDS_MAX = 500
CUT = "\u2026"


def ok_line(what: str) -> str:
    """The ask's line: what the action does, in its plan's own words (the summary and the reasons it needs an OK,
    finance.actions._what), then that the OK does it. OK_LINE only when the plan says nothing. The words are names a
    caller gave (a payee, a memo), so the line is a projection of them (`_projected`): a key, an s3:// link or a file
    path in them becomes a mark, and it is cut at a word past LINE_WORDS_MAX. The approver reads the exact action in
    the bound preview; only the OK's parties read the line (task_asks.PRIVATE_LINE is everyone else's)."""
    what = _projected(" ".join(str(what or "").split()).rstrip("."))
    return f"OK in Finance: {what}?\nIt is done once you OK it." if what else OK_LINE


def _projected(what: str) -> str:
    """`what` safe to show on an ask's line: each key (task_text_keys.masked), s3:// link and file path
    (hubdb_text.LINT_S3, LINT_PATH) replaced by a mark, then cut at a word to LINE_WORDS_MAX characters."""
    from ..... import hubdb_text, task_text_keys

    what = task_text_keys.masked(what)[0]
    what = hubdb_text.LINT_PATH.sub(CUT, hubdb_text.LINT_S3.sub(CUT, what))
    if len(what) > LINE_WORDS_MAX:
        what = what[: LINE_WORDS_MAX - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + CUT
    return what.strip()


def ok_ask(c: sqlite3.Connection, requester: str, person: str, title: str, subject: str, content: object) -> str:
    """Ask `person` (one person by name) for an OK bound to exactly `content`, on a task of its own titled `title`
    (backend/task_asks.py), its line saying what the action does (`ok_line`). The OK's requirement id."""
    asked = _A.ask_ok(
        c,
        requester,
        person,
        ok_line(title),
        shows=[subject],
        subject=subject,
        content=content,
        title=title[:200],
        opening=OK_LINE,  # the task's chat reaches more than the OK's parties: what it does is the ask's line alone
    )
    return str(asked["requirement_id"])


def ok_grant(c: sqlite3.Connection, requirement_id: str) -> Row | None:
    """The grant of an OK: who asked, the subject, the content's hash, who gave it (`ok_by_id`) and when it was used."""
    return cast(Row | None, _A.grant(c, requirement_id))


def ok_standing(c: sqlite3.Connection, requirement_id: str) -> str:
    """waiting, ok, sent_back, withdrawn or used (task_asks.standing)."""
    return str(_A.standing(c, requirement_id))


def ok_use(c: sqlite3.Connection, requirement_id: str, subject: str, content: object, by: str) -> None:
    """The gate before the act: passes once, for whoever asked, for exactly the content that was OK'd. Else Refused."""
    _A.use(c, requirement_id, subject, content, by)


def ok_withdraw(c: sqlite3.Connection, requirement_id: str, why: str) -> None:
    """Take back an OK nobody needs any more (a used one stays); the task it was asked on is closed with `why`."""
    _A.withdraw(c, requirement_id, why)


def ok_settle(c: sqlite3.Connection, requirement_id: str, note: str) -> None:
    """The task an OK was asked on ends with it: done with `note` once the OK was used."""
    _A.settle(c, requirement_id, note)


def content_hash(content: object) -> str:
    """The hash an OK is bound to (task_asks.content_hash)."""
    return str(_A.content_hash(content))


def queue_email(
    c: sqlite3.Connection,
    requester: str,
    addresses: list[str],
    subject: str,
    text: str,
    ref: str,
    metadata: dict[str, str],
    held: bool = True,
) -> str:
    """Freeze Finance's email on this install's transaction. A held email requires approval of its exact
    preview and returns the approval ID. Fixed early reminders follow the sending policy for money emails
    and return either an approval ID or "send:" and the queued send's ID."""
    from pathlib import Path
    from .....auth import Auth
    from ....channels.mail import email_sending
    from ....channels.mail.mail_lib import compose
    from .....store import Problem

    sending: Any = email_sending
    mime: Any = compose
    vault: Any = _vault(c)
    if vault is None:
        raise Refused("Finance's email queue is not available")
    store = vault.store
    database = next((str(row[2]) for row in c.execute("PRAGMA database_list") if row[1] == "main"), "")
    if not database or Path(database).resolve() != Path(store.settings.db_path).resolve():
        raise Refused("Finance's email queue belongs to another install")
    auth: Any = vault.auth or Auth(store)
    auth.sync_access(c)
    try:
        raw = str(mime.build(addresses, subject, text, from_addr=metadata["mailbox"]))
        queued = cast(
            Row,
            sending.enqueue(
                c,
                auth,
                requester,
                sending.Enqueue(mailbox=metadata["mailbox"], raw=raw, operation_id=ref),
                # Held Finance mail requires its own preview approval. Early reminders are payment demands,
                # so the ordinary money-mail policy applies.
                {"legal_or_money": None, "status": "finance_preview_required"}
                if held
                else {"legal_or_money": True, "status": "finance_fixed_text"},
                via="finance",
            ),
        )
        if queued["state"] == "blocked":
            raise Refused("The email send policy refused this invoice email: " + str(queued["decision"]["reasons"]))
    except Problem as exc:
        raise Refused(str(exc)) from exc
    # The send's OK (task_asks, `email_send:<id>`): the queue claims it before the provider is called, and nothing
    # sends a held Finance email without one.
    if queued.get("approval_id"):
        return str(queued["approval_id"])
    if held:
        raise Refused("Finance's email was not held for a person's OK")
    return "send:" + str(queued["id"])


def is_person(actor: str) -> bool:
    """Whether the actor is a person: only a person gives an OK."""
    return bool(_H.is_human(actor))


def known_actor(c: sqlite3.Connection, actor: str) -> bool:
    """Whether hubdb would accept `actor` as a writer (a roster person, a bot, or Tico)."""
    kind, _, ident = actor.partition(":")
    if actor == "keeper":
        return True
    if kind == "human":
        return c.execute("SELECT 1 FROM humans WHERE id=?", (ident,)).fetchone() is not None
    if kind == "bot":
        return c.execute("SELECT 1 FROM bots WHERE id=?", (ident,)).fetchone() is not None
    return False


# ------------------------------------------------------------------------------------------------ Gateway-billed usage
# A run is Gateway-billed when it ran on a Tico model (`gateway_connection.is_tico`) and not on a subscription. Costs
# come back as decimal text (SQLite's printf), so no float reaches Finance.
def _gateway(p: str = "") -> str:
    return f"{p}model LIKE 'tico-%' AND coalesce({p}billing, 'api') != 'subscription'"


_GATEWAY = _gateway()


def _runs() -> str:
    from ..... import usage_records

    return str(cast(Any, usage_records).RUNS)


def _video(models: Sequence[str], p: str = "") -> tuple[str, list[str]]:
    """The SQL test for a run segment on one of the Gateway's image models (`tico-image*`, and any model a meter row
    puts in category `image`), and its parameters."""
    test = f"{p}model LIKE 'tico-image%'"
    if not models:
        return test, []
    return f"({test} OR {p}model IN ({','.join('?' * len(models))}))", list(models)


def gateway_run_costs(
    c: sqlite3.Connection, after: str, through: str, video_models: Sequence[str] = ()
) -> dict[tuple[str, str], str]:
    """{(bot id, `ai` | `video`): USD as decimal text} for Gateway-billed runs that finished in (after, through]; a
    segment on an image model counts on `video`."""
    video, params = _video(video_models)
    rows = c.execute(
        f"SELECT bot, CASE WHEN {video} THEN 'video' ELSE 'ai' END, "
        f"printf('%.9f', sum(coalesce(est_cost_usd, 0))) FROM {_runs()} WHERE {_GATEWAY} "
        "AND finished_at > ? AND finished_at <= ? GROUP BY 1, 2",
        (*params, after, through),
    ).fetchall()
    return {(str(r[0] or ""), str(r[1])): str(r[2]) for r in rows}


def video_jobs(c: sqlite3.Connection, job_ids: Sequence[str], video_models: Sequence[str] = ()) -> set[str]:
    """The jobs whose Gateway-billed runs were all on image models. The runs are looked up by their ids: joined to the
    jobs' attempts instead, every run on record is read (_runs is a union, so the join does not reach its indexes)."""
    video, params = _video(video_models, "r.")
    out: set[str] = set()
    for i in range(0, len(job_ids), 500):
        jobs = list(job_ids[i : i + 500])
        # All of a job's runs are in its own batch, so each batch decides its jobs and keeps no runs for the next.
        job_of = {
            str(r[0]): str(r[1])
            for r in c.execute(f"SELECT id, job_id FROM attempts WHERE job_id IN ({','.join('?' * len(jobs))})", jobs)
        }
        on_video: set[str] = set()
        other: set[str] = set()
        runs = list(job_of)
        for n in range(0, len(runs), 500):
            chunk = runs[n : n + 500]
            rows = c.execute(
                f"SELECT r.id, CASE WHEN {video} THEN 1 ELSE 0 END FROM {_runs()} r "
                f"WHERE r.id IN ({','.join('?' * len(chunk))}) AND {_gateway('r.')}",
                (*params, *chunk),
            ).fetchall()
            for run, image in rows:
                (on_video if image else other).add(job_of[str(run)])
        out |= on_video - other
    return out


def run_holds_settled(c: sqlite3.Connection, month: str, through: str, page: int = 1000) -> list[tuple[str, str]]:
    """(hold id, source id) of every settled run hold no entry has taken in yet whose run finished in `month`
    (YYYY-MM, the month the Gateway bills it in) at or before `through`, read a page at a time. A run's finish is its
    job's last turn's `finished_at`; a hold with no turn on record goes by when it settled. Read from the
    index of those holds alone: one an entry has taken in stays settled, so any other index walks more every month."""
    out: list[tuple[str, str]] = []
    last = ""
    while True:
        rows = c.execute(
            "SELECT id, source_id FROM (SELECT h.id, h.source_id, coalesce((SELECT max(a.settled_at) FROM attempts a "
            "WHERE a.job_id = substr(h.source_id, 5)), h.settled_at) AS finished_at "
            "FROM fin_holds h INDEXED BY fin_holds_untaken "
            "WHERE h.source='run' AND h.status='settled' AND h.entry_id IS NULL AND h.id>?) "
            "WHERE substr(finished_at, 1, 7)=? AND finished_at<=? ORDER BY id LIMIT ?",
            (last, month, through, page),
        ).fetchall()
        out += [(str(r[0]), str(r[1])) for r in rows]
        if len(rows) < page:
            return out
        last = str(rows[-1][0])


def live_expired_run_holds(c: sqlite3.Connection, at: str) -> list[str]:
    """Run holds past their expiry whose job is still out with a runner (leased, running, or not yet known to have
    ended)."""
    return [
        str(r[0])
        for r in c.execute(
            "SELECT h.id FROM fin_holds h JOIN jobs j ON j.id = substr(h.source_id, 5) WHERE h.source='run' "
            "AND h.status='held' AND h.expires_at IS NOT NULL AND h.expires_at<=? AND substr(h.source_id, 1, 4)='job:' "
            "AND j.state IN ('leased', 'running', 'uncertain')",
            (at,),
        )
    ]


def gateway_decision_costs(c: sqlite3.Connection, after: str, through: str) -> dict[str, str]:
    """{caller actor: USD as decimal text} for decision calls on the Gateway's model in (after, through], from the
    judge audit (`judge.call` rows name who asked)."""
    rows = c.execute(
        "SELECT actor, printf('%.9f', sum(coalesce(json_extract(detail, '$.cost_usd'), 0))) "
        "FROM events WHERE action='judge.call' AND created_at > ? AND created_at <= ? "
        "AND json_extract(detail, '$.model') LIKE 'tico-%' GROUP BY actor",
        (after, through),
    ).fetchall()
    return {str(r[0] or ""): str(r[1]) for r in rows}


def run_gateway_cost(c: sqlite3.Connection, turn_id: str) -> str | None:
    """What one run cost on the Gateway (USD as decimal text), or None when no part of it was Gateway-billed."""
    row = c.execute(
        f"SELECT count(*), printf('%.9f', sum(coalesce(est_cost_usd, 0))) FROM {_runs()} WHERE id=? AND {_GATEWAY}",
        (turn_id,),
    ).fetchone()
    return str(row[1]) if row and int(row[0]) else None


# The two arms of usage_records.RUNS, each as a bot's token-priced runs newest first. Asked apart, because one ORDER BY
# over their UNION ALL reads and groups every run in the window before its LIMIT; each of these stops at its limit on its
# own index (usage_facts_bot_priced, attempts_bot_priced), whose WHERE these repeat word for word so SQLite may use it.
# All of a run's segments are recorded at once under one started_at, so grouping by both keeps a run whole.
_PRICED_FACTS = (
    "SELECT f.started_at, f.run_id FROM usage_facts f WHERE f.source = 'estimate' AND "
    "coalesce(f.billing, 'api') != 'subscription' AND f.bot_id=? AND f.started_at >= ? "
    "GROUP BY f.started_at, f.run_id ORDER BY f.started_at DESC, f.run_id DESC LIMIT ?"
)
_PRICED_ATTEMPTS = (
    "SELECT t.created_at, t.id FROM attempts t WHERE t.settled_at IS NOT NULL AND "
    "coalesce(t.billing, 'api') != 'subscription' AND (t.job_id IS NULL OR t.trigger IS NOT NULL) AND "
    "t.bot_id=? AND t.created_at >= ? AND NOT EXISTS "
    "(SELECT 1 FROM usage_facts f WHERE f.run_id=t.id AND f.source='estimate') "
    "ORDER BY t.created_at DESC, t.id DESC LIMIT ?"
)


def bot_average_run(c: sqlite3.Connection, bot: str, since: str, most: int) -> str | None:
    """A bot's average token-priced cost per run over its last `most` such runs started since `since`, or None. Runs
    count whichever key paid for them (the Gateway or the bot's own key); a flat subscription's run never does (§9).
    Every claim asks this inside its write transaction, so it reads those runs only, not the whole window."""
    if most <= 0:
        return None  # no runs asked for: SQLite reads a negative LIMIT as no limit
    newest = [(str(r[0]), str(r[1])) for r in c.execute(_PRICED_FACTS, (bot, since, most))]
    # A run with no fact counts only when it is newer than the last one already found: most attempts have a fact, so
    # without this floor the walk passes over every one of them back to `since`.
    floor = newest[-1][0] if len(newest) == most else since
    newest += [(str(r[0]), str(r[1])) for r in c.execute(_PRICED_ATTEMPTS, (bot, floor, most))]
    ids = [run for _, run in sorted(newest, reverse=True)[:most]]
    if not ids:
        return None
    row = c.execute(
        f"SELECT printf('%.9f', avg(cost)) FROM (SELECT sum(coalesce(est_cost_usd, 0)) AS cost FROM {_runs()} "
        f"WHERE id IN ({','.join('?' * len(ids))}) AND coalesce(billing, 'api') != 'subscription' GROUP BY id)",
        ids,
    ).fetchone()
    return str(row[0])


def idle_bot_cards(c: sqlite3.Connection, at: str, days: int) -> dict[str, str]:
    """Each card a bot holds whose bot is archived, or has run no turn since `days` before `at`: card id -> the bot's
    slug (a holder is `bot:<id>`; the slug is what a person reads). A bot that never ran is idle; a holder with no bot
    row is not judged. The bot facts are the hub's (bots)."""
    holders = {
        str(r[0]): str(r[1]).split(":", 1)[1]
        for r in c.execute("SELECT id, holder FROM fin_cards WHERE holder LIKE 'bot:%' AND status <> 'canceled'")
    }
    ids = sorted(set(holders.values()))
    if not ids:
        return {}
    cutoff = shift(at, -days)
    idle = {
        str(r[0]): str(r[1] or r[0])
        for r in c.execute(
            f"SELECT id, slug, state, last_turn_at FROM bots WHERE id IN ({','.join('?' * len(ids))})", ids
        )
        if str(r[2] or "") == "archived" or not r[3] or str(r[3]) < cutoff
    }
    return {card: idle[bot_id] for card, bot_id in holders.items() if bot_id in idle}


def record_meter(c: sqlite3.Connection, month: str, as_of: str, charged: Mapping[str, int], at: str) -> int:
    """Keep one read of the Gateway's meter as usage facts beside the install's estimates (backend/usage_facts.py):
    {model: month-to-date charged nanodollars}. The facts added."""
    from ..... import usage_facts

    return int(cast(Any, usage_facts).record_meter(c, month, as_of, dict(charged), at))


def usage_reconciled(c: sqlite3.Connection, month: str) -> dict[str, dict[str, int | None]]:
    """{model: {estimated_nano, metered_nano, amount_nano}} of a month's Gateway-billed usage; the amount is the meter's
    where it has read the model."""
    from ..... import usage_facts

    found = cast(dict[str, dict[str, Any]], cast(Any, usage_facts).reconciled(c, month))
    return {
        str(model): {key: (None if value is None else int(value)) for key, value in row.items()}
        for model, row in found.items()
    }


def attempt_job(c: sqlite3.Connection, attempt_id: str) -> str | None:
    row = c.execute("SELECT job_id FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    return str(row[0]) if row and row[0] else None


# ------------------------------------------------------------------------------------------------ telling people
def notice(c: sqlite3.Connection, person: str, text: str) -> None:
    """A Tico notice to one person, the kind usage limits send."""
    _H.say(c, _H.TICO_ACTOR, person, text, kind="notice")


def bot_note(c: sqlite3.Connection, bot: str, text: str) -> str:
    """A Tico note for a bot's next run: the line it is given when its next turn starts. Its id."""
    ident = str(_H.new_id())
    c.execute(
        "INSERT INTO notes(id,from_actor,to_actor,body,created_at) VALUES(?,?,?,?,?)",
        (ident, _H.TICO_ACTOR, bot, text[: int(_H.NOTE_MAX)], str(_H.now())),
    )
    _H.event(c, _H.TICO_ACTOR, "note.create", ident, {"to": bot, "finance": True})
    return ident


def needs_you(c: sqlite3.Connection, person: str, title: str, body: str, *, private: bool | None = None) -> str | None:
    """One Needs-you item (a Tico task the person owns); an open one with the same title is reused. None when the
    person cannot be given one. `private` (True for a notice that names an amount) keeps it to the person and its
    requester; left None, Tico's default applies."""
    try:
        from ..... import person_asks

        # Agent Ops' question to the person on their task (person_asks), so the item is in their Needs you.
        made: Any = person_asks.task_for(
            c,
            _H.TICO_ACTOR,
            title[:200],
            body,
            person,
            question=title[:200],
            why=person_asks.first_sentence(body) or "Finance needs a person to act on this.",
            deduplicate=True,
            private=private,
            lint=True,
        )
    except _H.Refused:
        return None
    task: Mapping[str, Any] = cast(Mapping[str, Any], made) if isinstance(made, Mapping) else {}
    found: object = task.get("id")
    return str(found) if found else None


def emit(c: sqlite3.Connection, name: str, subject: str, data: Mapping[str, object]) -> None:
    """A Finance event to Tico's rules (a sourceless `judge_event`) and automations, with ids only."""
    from ..... import rules

    R: Any = rules
    facts = dict(data)
    R.judge_event(
        c, name, {"subject": subject, "type": subject, "delivery": str(facts.get("event_id") or subject), "data": facts}
    )
    _H.hook(c, name, subject, lambda: facts, _H.TICO_ACTOR)


def person_by_email(c: sqlite3.Connection, email: str) -> str:
    row = (
        c.execute("SELECT id FROM humans WHERE lower(email)=?", (email.strip().lower(),)).fetchone() if email else None
    )
    return "human:" + str(row[0]) if row else ""


# ------------------------------------------------------------------------------------------------ the Gateway link
def gateway_connected(c: sqlite3.Connection, settings: object) -> bool:
    from ..... import gateway_connection

    return bool(cast(Any, gateway_connection).connected(c, settings))


def gateway_target(c: sqlite3.Connection, vault: object, settings: object) -> tuple[str, str, str]:
    """(key, base URL, the target's fingerprint) for a call to the Gateway; key '' when none is set. The key is never
    logged; the fingerprint names which key and address without it (`gateway_fingerprint`)."""
    from ..... import gateway_connection

    secret, base, fingerprint = cast(tuple[str, str, object], cast(Any, gateway_connection).target(c, vault, settings))
    return str(secret or ""), str(base or ""), _bound(fingerprint, base)


def gateway_fingerprint(c: sqlite3.Connection, settings: object) -> str:
    """Which Gateway key and address a call would use now, without unsealing the key: the connection's fingerprint (the
    saved revision, which every key or URL save, clear and rotation adds one to, or a digest of the environment's key
    and URL) with the address. A saved key's address can also come from the environment, which no revision follows."""
    from ..... import gateway_connection

    GC = cast(Any, gateway_connection)
    return _bound(GC.fingerprint(c, settings), GC.url(c, settings))


def _bound(fingerprint: object, base: object) -> str:
    """`fingerprint@address`, '' with no connection. The address holds no secret (`safe_base` refuses a password)."""
    return f"{fingerprint}@{base}" if fingerprint else ""


def credential_secret(c: sqlite3.Connection, vault: object, credential_id: str) -> str:
    """A stored credential's secret, read at use time ("" when it is gone or holds none). Never logged or kept."""
    row = c.execute("SELECT * FROM credentials WHERE id=?", (credential_id,)).fetchone()
    # A website login (backend/website_tools.py) is never a provider key: its value goes to a browser only. Nor is a
    # secret the server itself uses (the Slack app's tokens): the vault never opens one by an id it was handed.
    if row is None or row["ciphertext"] is None or vault is None or row["kind"] in ("login", "service"):
        return ""
    return str(cast(Any, vault).cipher.decrypt(c, row) or "")


# The credential vault (backend/credentials.py `Vault`) is the store's own: `store.credential_vault`, bound when its app is
# built (credentials.wire) or by `bind_vault`, and handed by the store to each connection it gives out
# (store.py `_take`). Finance reads it from the connection, so two apps or stores in one process never seal, open or
# queue with each other's. A payee's bank details are sealed into a vault row the moment they are asked for; Finance
# keeps only the row's id.
SEALED_KIND, SEALED_SOURCE = "password", "finance"


def bind_vault(store: Any, vault: object | None) -> None:
    """Bind `vault` to `store` (a store with no app: a script, a test): each connection it gives out from now on seals
    and opens with it. An app binds its own when it is built."""
    store.credential_vault = vault


def _vault(c: sqlite3.Connection) -> Any:
    """The vault bound to the store that gave out `c`; None for a connection no store gave out, or a store with none."""
    return getattr(c, "credential_vault", None)


def _cipher(c: sqlite3.Connection) -> Any:
    vault = _vault(c)
    if vault is None or not getattr(vault, "configured", False):
        raise Refused("the credential vault is not set up, so bank details cannot be kept")
    return vault.cipher


def fingerprint(c: sqlite3.Connection, context: str, value: str) -> str:
    """A keyed fingerprint (HMAC-SHA256 with the vault's data key) of `value`: compares bank details without keeping
    them, and cannot be guessed offline from the database alone."""
    import hashlib
    import hmac

    key = cast(bytes, _cipher(c).key(c))
    return hmac.new(key, f"tico-finance:{context}:".encode() + value.encode(), hashlib.sha256).hexdigest()


def seal_credential(c: sqlite3.Connection, name: str, value: str, preview: str, by: str, at: str) -> str:
    """`value` sealed into a new vault row (Tools > Credentials, source finance); its id."""
    cipher = _cipher(c)
    cid = new_id()
    ciphertext, nonce = cipher.encrypt(c, cid, value)
    c.execute(
        "INSERT INTO credentials(id,name,kind,preview,ciphertext,nonce,source,created_at,updated_at,updated_by,"
        "created_by) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (cid, name[:150], SEALED_KIND, preview, ciphertext, nonce, SEALED_SOURCE, at, at, by, by),
    )
    return cid


def open_credential(c: sqlite3.Connection, credential_id: str) -> str:
    """A sealed value, read at send time ("" when it is gone). Never logged or kept."""
    row = c.execute("SELECT * FROM credentials WHERE id=? AND source=?", (credential_id, SEALED_SOURCE)).fetchone()
    if row is None or row["ciphertext"] is None:
        return ""
    return str(_cipher(c).decrypt(c, row) or "")


def drop_credential(c: sqlite3.Connection, credential_id: str) -> None:
    """Delete a vault row Finance sealed (an action that never ran: declined, withdrawn, expired or failed)."""
    c.execute(
        "DELETE FROM credential_grants WHERE credential_id=? AND credential_id IN "
        "(SELECT id FROM credentials WHERE source=?)",
        (credential_id, SEALED_SOURCE),
    )
    c.execute("DELETE FROM credentials WHERE id=? AND source=?", (credential_id, SEALED_SOURCE))


def _identity(c: sqlite3.Connection, actor: str) -> Any:
    """The vault's view of `actor` (backend/auth.py `Identity`), with no more rights than they hold: a bot as itself,
    a person rebuilt the way deferred work rebuilds them (`Auth.identity_for_actor`). None for anyone else, or a
    person who has left or whose sign-in is off."""
    from ..... import access, auth

    A: Any = auth
    if actor.startswith("bot:"):
        try:  # as bot auth resolves it: an archived or paused bot, or one with no current credential, is no one
            return A.bot_identity(c, actor)
        except A.Problem:
            return None
    if not actor.startswith("human:"):
        return None
    vault: Any = _vault(c)
    signed: Any = getattr(vault, "auth", None)
    if signed is not None:
        try:
            return signed.identity_for_actor(c, actor)
        except A.Problem:
            return None
    # A vault registered without the app's sign-in (a worker or a test): the same rebuild, the owner in force by email
    # as Auth.identity_for_actor does (backend/access.py load_owner, which follows a transfer).
    if A.standing(c, actor.partition(":")[2]):
        return None
    email = person_email(c, actor)
    owner = str(cast(Any, access).load_owner(c, vault.store.settings)["email"])
    return A.Identity(actor, "owner" if email and email == owner else "human", email=email)


def may_use_credential(c: sqlite3.Connection, actor: str, credential_id: str) -> bool:
    """Whether `actor` may put this stored credential to use: the vault's rule (backend/credentials.py `usable`), with
    the actor's own rights. A Finance connection reads only a credential its creator may use, so a finance admin can
    never send a key they could not use themselves to a provider. False with no vault registered."""
    from ..... import credentials

    vault: Any = _vault(c)
    if vault is None:
        return False
    who = _identity(c, actor)
    if who is None:
        return False
    return bool(cast(Any, credentials).usable(c, who, credential_id, vault.admins_now(c)))


def credential_exists(c: sqlite3.Connection, credential_id: str) -> bool:
    return (
        c.execute("SELECT 1 FROM credentials WHERE id=? AND ciphertext IS NOT NULL", (credential_id,)).fetchone()
        is not None
    )


def after_commit(c: sqlite3.Connection, fn: Callable[[], None]) -> None:
    """Run `fn` once the caller's transaction commits (a doorbell); at once on a connection that has no such list."""
    pending = cast(list[Callable[[], None]] | None, getattr(c, "after_commit", None))
    if pending is None:
        fn()
    elif fn not in pending:
        pending.append(fn)


# ------------------------------------------------------------------------------------------------ Finance's webhooks
def finance_hook_calls(c: sqlite3.Connection, at: str, most: int) -> list[Row]:
    """Calls to Finance's triggers (consumer = finance, backend/triggers.py) still kept, newest first, bodies included."""
    return list(
        c.execute(
            "SELECT b.trigger_id, b.delivery, b.received_at, b.type, b.via, b.outcome, b.body FROM trigger_bodies b "
            "JOIN triggers t ON t.id=b.trigger_id WHERE t.deleted_at IS NULL AND t.consumer='finance' "
            "AND b.expires_at>? ORDER BY b.received_at DESC, b.delivery DESC LIMIT ?",
            (at, most),
        ).fetchall()
    )


# ------------------------------------------------------------------------------------------------ the view version
# Who sees what follows the org chart, so a change to it moves `fin_view_versions` (what cached views key on). SQLite
# triggers catch every writer: the roster document (groups, teams, people's managers), a bot's manager or team, a bot
# joining, leaving or being archived. A roster edit that changes none of these moves it too; that only costs a cache.
_BUMP = (
    "UPDATE fin_view_versions SET version=version+1, reason='{why}', "
    "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=1"
)
# A bot's declared team and manager are keys of its settings' `extra` (backend/bot_settings.py).
_TEAM = (
    "CASE WHEN json_valid(OLD.extra) AND json_valid(NEW.extra) "
    "THEN json_extract(OLD.extra, '$.team') IS NOT json_extract(NEW.extra, '$.team') "
    "OR json_extract(OLD.extra, '$.reports_to') IS NOT json_extract(NEW.extra, '$.reports_to') "
    "ELSE OLD.extra IS NOT NEW.extra END"
)
ORG_TRIGGERS = (
    ("fin_view_roster_insert", "AFTER INSERT ON registry_metadata WHEN NEW.key = 'people'", "roster"),
    (
        "fin_view_roster_update",
        "AFTER UPDATE OF value ON registry_metadata WHEN NEW.key = 'people' AND OLD.value IS NOT NEW.value",
        "roster",
    ),
    ("fin_view_bot_insert", "AFTER INSERT ON bot_config", "bot added"),
    ("fin_view_bot_delete", "AFTER DELETE ON bot_config", "bot removed"),
    (
        "fin_view_bot_update",
        "AFTER UPDATE OF reports_to ON bot_config WHEN OLD.reports_to IS NOT NEW.reports_to",
        "reports to",
    ),
    ("fin_view_bot_settings_insert", "AFTER INSERT ON bot_settings", "reports to"),
    ("fin_view_bot_settings_update", f"AFTER UPDATE OF extra ON bot_settings WHEN {_TEAM}", "reports to"),
    (
        "fin_view_bot_archive",
        "AFTER UPDATE OF state ON bots WHEN (OLD.state = 'archived') IS NOT (NEW.state = 'archived')",
        "bot archived",
    ),
)


def watch_org(c: sqlite3.Connection) -> None:
    """Make the org-chart triggers that move the view version, and the version's row: a trigger's UPDATE moves nothing
    while the row is absent, and view_version reads an absent row as 0, so the row starts at 0. Idempotent."""
    c.execute("INSERT OR IGNORE INTO fin_view_versions(id, version, reason, updated_at) VALUES(1, 0, '', ?)", (now(),))
    for name, when, why in ORG_TRIGGERS:
        c.execute(f"CREATE TRIGGER IF NOT EXISTS {name} {when} BEGIN {_BUMP.format(why=why)}; END")
