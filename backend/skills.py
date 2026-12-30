"""The company skills directory (Library › Skills): proposals, review and approval, and installs (docs/skills.md; spec
reports/2026-11-05-company-skills/spec.md in emp-tico-open-source).

A skill is an immutable, versioned bundle identified by its sha256 (clients/skills.py has the rules and the sha). Anyone who
is a person or a bot proposes a new skill or an update; an admin approves it. Approval is one transaction against the exact
bundle that was screened and the version it was based on: if either moved, it is refused until the bundle is screened again
(`not_screened`, `stale`). An install is explicit: a row per bot or person, latest or pinned, and the runner or the skills
helper reports the sha it actually staged (`skill_receipts`), so the page can show both what was asked and what is there.

Screening itself (track 3) fills `skill_screenings`; the runtime that stages and serves bundles (backend/skill_runtime.py)
reads `resolved_installs` from here. Events name ids and the skill's name only: never a file's contents.
"""

import json
import uuid

from fastapi import Query, Request

from clients import botcopy
from clients import skills as bundles
from . import api_routing
from . import hubdb as H
from . import models as M
from . import skill_catalog as SC
from . import skill_library as SL
from . import skill_screening
from .store import Problem
from .api_contract import api_v2
from .deps import Injected

PEOPLE_AND_BOTS = (
    "owner",
    "human",
    "bot",
)  # a person's own rights, or a bot's; never a runner, a service key or a device
REVIEWED = ("pending", "approved", "declined", "withdrawn")
DIFF_CAP = 90_000
LIST_CAP = 500

# The bundle rules and the sha are the clients' (clients/skills.py), so the command and the server cannot disagree.
bundle_sha = bundles.bundle_sha


def validate_bundle(name, files):
    """The bundle, checked: {files (sorted), description, sha256}. Refuses with the reason (422), never truncates."""
    problem = bundles.bundle_problem(name, files)
    if problem:
        raise Problem("skill_bundle", problem, 422)
    normalized = bundles.normalize(files)
    return {
        "files": normalized,
        "description": bundles.description_of(normalized),
        "sha256": bundles.bundle_sha(normalized),
    }


def _id(prefix):
    return prefix + uuid.uuid4().hex[:24]


def _row(c, sql, args=()):
    found = c.execute(sql, args).fetchone()
    return dict(found) if found else None


def _json(text, default):
    try:
        value = json.loads(text) if isinstance(text, str) else text
    except ValueError:
        return default
    return default if value is None else value


def _actor(c, who):
    """(type, id) of whoever is acting: a bot by its row, a person by the id in their actor."""
    if who.role == "bot" and H.is_bot(who.actor):
        bot = H.resolve_bot(c, H.actor_id(who.actor))
        if bot:
            return "Bot", bot["id"]
    return "Human", H.actor_id(who.actor)


def _admin(auth, who):
    """The owner or an admin, on their own click: never a bot, never someone acting for them."""
    return (
        who.role in ("owner", "human")
        and not getattr(who, "via", None)
        and auth.company_role(who) in ("owner", "admin")
    )


def _skill(c, name):
    return _row(c, "SELECT * FROM skills WHERE name=?", (name,))


# Tico's own skill: Tico made it and its latest version is Tico's (no person approved one on top, or brought it back).
_FROM_TICO = "(s.created_by_type = '" + SL.TICO + "' AND v.id IS NOT NULL AND v.approved_by_id IS NULL)"


def _from_tico(c, skill):
    """Whether this skills row is Tico's own (`_FROM_TICO`)."""
    row = c.execute(
        "SELECT " + _FROM_TICO + " FROM skills s LEFT JOIN skill_versions v ON v.id = s.latest_version_id WHERE s.id=?",
        (skill["id"],),
    ).fetchone()
    return bool(row and row[0])


def _skill_or_404(c, name):
    skill = None if name in bundles.RESERVED else _skill(c, name)
    if not skill or skill["deleted_at"]:  # a retired skill (backend/skill_library.py) is not in the directory
        raise Problem("not_found", f"No skill named {name}", 404)
    return skill


def _version(c, skill_id, number):
    return _row(c, "SELECT * FROM skill_versions WHERE skill_id=? AND number=?", (skill_id, number))


def _version_by_id(c, version_id):
    return _row(c, "SELECT * FROM skill_versions WHERE id=?", (version_id,)) if version_id else None


def _version_view(row, with_files=False):
    value = {
        "number": row["number"],
        "sha256": row["sha256"],
        "description": row["description"],
        "approved_at": row["approved_at"],
        "approved_by_id": row["approved_by_id"],
    }
    if with_files:
        value["files"] = _json(row["files"], [])
    return value


# The latest screening's reason and judge call ride on the proposal row, so the list, a rescreen's answer and the
# proposal's own page all say why one was not screened (docs/skills.md "Not screened"); `screen_failures` counts the
# not_screened rows since the last screened one, so a rescreen that fails again says so.
_LATEST_SCREEN = "(SELECT s.{col} FROM skill_screenings s WHERE s.proposal_id = p.id ORDER BY s.created_at DESC, s.rowid DESC LIMIT 1)"
_PROPOSAL_SQL = (
    "SELECT p.*, bv.number AS base_number, v.number AS version_number, "
    + _LATEST_SCREEN.format(col="reason")
    + " AS screen_reason, "
    + _LATEST_SCREEN.format(col="judge_call_id")
    + " AS screen_judge_call_id, "
    "(SELECT COUNT(*) FROM skill_screenings s WHERE s.proposal_id = p.id AND s.status = 'not_screened' AND "
    "s.rowid > COALESCE((SELECT MAX(k.rowid) FROM skill_screenings k WHERE k.proposal_id = p.id AND "
    "k.status = 'screened'), 0)) AS screen_failures "
    "FROM skill_proposals p "
    "LEFT JOIN skill_versions bv ON bv.id = p.base_version_id LEFT JOIN skill_versions v ON v.id = p.version_id"
)

# What an admin does about each reason a proposal was not screened (the Skills page says the same words).
SCREEN_REASONS = {
    "oversize": "The skill is too big to screen (its screening state is over 120,000 characters). Make it smaller and propose it again.",
    "cap": "The monthly spend cap for model calls is reached. Raise the cap or wait for it to reset, then re-run screening.",
    "unavailable": "No screening model is available: none is connected, or it refused its key. Connect Agent Tools or add a company API key or an OpenRouter key in Settings > Providers (or check its key), then re-run screening. With none connected, an owner or admin who has read every file can approve it unscreened.",
    "timeout": "The screening model did not answer in time. Re-run screening.",
    "error": "Screening failed. Re-run it; if it fails again, send support the judge call id, if there is one.",
}
NO_REASON = "No reason was recorded. Re-run screening."


def _proposal(c, pid):
    row = _row(c, _PROPOSAL_SQL + " WHERE p.id=?", (pid,))
    if not row:
        raise Problem("not_found", "No such skill proposal", 404)
    return row


def _proposal_view(row):
    return {
        "id": row["id"],
        "name": row["name"],
        "status": row["status"],
        "screen_status": row["screen_status"],
        **_screen_reason(row),
        "sha256": row["sha256"],
        "description": row["description"],
        "note": row["note"],
        "source": _json(row["source"], {}),
        "base_version": row["base_number"],
        "version": row["version_number"],
        "proposed_by": {"type": row["proposed_by_type"], "id": row["proposed_by_id"]},
        "task_id": row["task_id"],
        "decided_by_id": row["decided_by_id"],
        "decided_at": row["decided_at"],
        "decline_reason": row["decline_reason"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _screen_reason(row):
    """Why a not_screened proposal was not screened, what to do about it, and how many screens in a row failed. Only a
    not_screened row carries a reason: a pending one waits for its next screen, so the last reason no longer stands."""
    failed = row["screen_status"] == "not_screened"
    reason = row["screen_reason"] if failed else None
    return {
        "screen_reason": reason,
        "screen_action": SCREEN_REASONS.get(reason or "", NO_REASON) if failed else None,
        "screen_failures": row["screen_failures"] or 0,
        "judge_call_id": row["screen_judge_call_id"],
    }


def _mine(c, who, row):
    typ, ident = _actor(c, who)
    return row["proposed_by_type"] == typ and row["proposed_by_id"] == ident


def _latest_screening(c, pid):
    return _row(
        c, "SELECT * FROM skill_screenings WHERE proposal_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1", (pid,)
    )


def _screening_view(row):
    return {
        "id": row["id"],
        "sha256": row["sha256"],
        "base_version_id": row["base_version_id"],
        "question_set": row["question_set"],
        "status": row["status"],
        "reason": row["reason"],
        "verdict": row["verdict"],
        "risk": row["risk"],
        "summary": row["summary"],
        "findings": _json(row["findings"], []),
        "patterns": _json(row["patterns"], []),
        "judge_call_id": row["judge_call_id"],
        "created_at": row["created_at"],
    }


def _diff(before, after):
    """The unified diff per file between two bundles, capped (botcopy.unified per file)."""
    old = {item["path"]: item["content"].encode("utf-8") for item in before}
    new = {item["path"]: item["content"].encode("utf-8") for item in after}
    parts = [
        botcopy.unified(rel, old.get(rel), new.get(rel), cut=20_000)
        for rel in sorted(set(old) | set(new))
        if old.get(rel) != new.get(rel)
    ]
    return "".join(parts)[:DIFF_CAP]


_INSTALL_SQL = (
    "SELECT i.id, i.skill_id, i.target_type, i.target_id, i.version_policy, i.created_at, i.updated_at, "
    "s.name AS skill_name, lv.number AS latest_number, lv.sha256 AS latest_sha256, "
    "pv.number AS pinned_number, pv.sha256 AS pinned_sha256, "
    "r.sha256 AS staged_sha256, r.staged_at AS staged_at, r.source AS staged_source, "
    "b.display_name AS bot_name, hu.name AS human_name "
    "FROM skill_installs i JOIN skills s ON s.id = i.skill_id "
    "LEFT JOIN skill_versions lv ON lv.id = s.latest_version_id "
    "LEFT JOIN skill_versions pv ON pv.id = i.pinned_version_id "
    "LEFT JOIN skill_receipts r ON r.target_type = i.target_type AND r.target_id = i.target_id AND r.skill_id = i.skill_id "
    "LEFT JOIN bots b ON i.target_type = 'Bot' AND b.id = i.target_id "
    "LEFT JOIN humans hu ON i.target_type = 'Human' AND hu.id = i.target_id"
)


def _installs(c, where="1=1", args=()):
    return [
        dict(row)
        for row in c.execute(_INSTALL_SQL + " WHERE " + where + " ORDER BY s.name, i.created_at", args).fetchall()
    ]


def _install_view(row):
    pinned = row["version_policy"] == "pinned"
    number, sha = (
        (row["pinned_number"], row["pinned_sha256"]) if pinned else (row["latest_number"], row["latest_sha256"])
    )
    return {
        "id": row["id"],
        "name": row["skill_name"],
        "version_policy": row["version_policy"],
        "pinned_version": row["pinned_number"] if pinned else None,
        "target": {"type": row["target_type"], "id": row["target_id"], "name": row["bot_name"] or row["human_name"]},
        "desired": {"number": number, "sha256": sha} if sha else None,
        "staged": {"sha256": row["staged_sha256"], "staged_at": row["staged_at"], "source": row["staged_source"]}
        if row["staged_sha256"]
        else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _may_see(c, auth, who, target_type, target_id):
    """Whether the caller may see an install for this target: a person's own, an admin's all, a bot's when they see the bot."""
    if target_type == "Human":
        return target_id == H.actor_id(who.actor) or _admin(auth, who)
    return _admin(auth, who) or bool(auth.bot_access(c, who, target_id)["see"])


def _target(c, auth, who, target_type, target_id):
    """The target's id, when the caller may install for it: a bot needs write on it; a person, that person or an admin."""
    if target_type == "Bot":
        bot = H.resolve_bot(c, target_id)
        if not bot:
            raise Problem("not_found", "No such bot", 404)
        auth.require_write(c, who, bot["id"])
        return bot["id"]
    human = H.human(c, target_id)
    if not human:
        raise Problem("not_found", "No such person", 404)
    if human["id"] != H.actor_id(who.actor) and not _admin(auth, who):
        raise Problem("forbidden", "Only that person or an admin installs a skill for them", 403)
    return human["id"]


def _pin(c, skill, policy, number):
    if policy == "latest":
        if number is not None:
            raise Problem("validation", "Name a pinned_version only with version_policy pinned", 422)
        return None
    if number is None:
        raise Problem("validation", "A pinned install names its pinned_version", 422)
    version = _version(c, skill["id"], number)
    if not version:
        raise Problem("not_found", f"{skill['name']} has no version {number}", 404)
    return version["id"]


ROLE_COPY = "already has {name} from its role; installing it too would give it a second copy"


def _install(c, auth, who, skill, target_type, target_id, policy, number, from_role, left_out=None):
    """The install's id. A bot whose role ships a skill of this name (`from_role`, {bot id: names}) has it in its
    repository already: refused (409 has_from_role), or with `left_out` (a team's install) left out and None."""
    tid = _target(c, auth, who, target_type, target_id)
    if target_type == "Bot" and skill["name"] in from_role.get(tid, ()):
        if left_out is not None:
            left_out.append({"target_type": target_type, "target_id": tid})
            return None
        bot = H.resolve_bot(c, tid) or {}
        who_has = bot.get("display_name") or bot.get("slug") or "This agent"
        raise Problem("has_from_role", f"{who_has} " + ROLE_COPY.format(name=skill["name"]), 409)
    pinned = _pin(c, skill, policy, number)
    typ, ident = _actor(c, who)
    now = H.now()
    row = _row(
        c,
        "SELECT * FROM skill_installs WHERE skill_id=? AND target_type=? AND target_id=?",
        (skill["id"], target_type, tid),
    )
    if row:
        c.execute(
            "UPDATE skill_installs SET version_policy=?, pinned_version_id=?, installed_by_type=?, installed_by_id=?, updated_at=? "
            "WHERE id=?",
            (policy, pinned, typ, ident, now, row["id"]),
        )
        install_id = row["id"]
    else:
        install_id = _id("ski_")
        c.execute(
            "INSERT INTO skill_installs (id, skill_id, target_type, target_id, version_policy, pinned_version_id, installed_by_type, "
            "installed_by_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (install_id, skill["id"], target_type, tid, policy, pinned, typ, ident, now, now),
        )
    H.event(
        c,
        who.actor,
        "skill.installed",
        install_id,
        {"name": skill["name"], "target_type": target_type, "target_id": tid, "version_policy": policy},
    )
    return install_id


def _install_row(c, install_id):
    return _installs(c, "i.id=?", (install_id,))[0]


ON_CAP = 3  # targets named per skill on the directory; the rest is installs_count


def _installed_on(c, auth, who, skill_ids):
    """{skill id: [{type, id, name}]}: the first ON_CAP installs of each skill the caller may see (bots, then people,
    by name), read in one pass with one access check for all the bots."""
    if not skill_ids:
        return {}
    rows = c.execute(
        "SELECT i.skill_id, i.target_type, i.target_id, b.display_name AS bot_name, hu.name AS human_name "
        "FROM skill_installs i "
        "LEFT JOIN bots b ON i.target_type = 'Bot' AND b.id = i.target_id "
        "LEFT JOIN humans hu ON i.target_type = 'Human' AND hu.id = i.target_id "
        f"WHERE i.skill_id IN ({','.join('?' * len(skill_ids))}) "
        "ORDER BY i.skill_id, i.target_type, COALESCE(b.display_name, hu.name, i.target_id) COLLATE NOCASE",
        skill_ids,
    ).fetchall()
    admin, me = _admin(auth, who), H.actor_id(who.actor)
    bots = sorted({r["target_id"] for r in rows if r["target_type"] == "Bot"})
    seen = (
        {b for b, level in auth.bot_accesses(c, who, bots).items() if level.get("see")} if bots and not admin else set()
    )
    out = {}
    for r in rows:
        names = out.setdefault(r["skill_id"], [])
        if len(names) >= ON_CAP:
            continue
        ident = r["target_id"]
        if not (admin or (ident in seen if r["target_type"] == "Bot" else ident == me)):
            continue
        names.append({"type": r["target_type"], "id": ident, "name": r["bot_name"] or r["human_name"]})
    return out


def _directory_details(c, skill_ids):
    """{skill id: row of its latest version's number, sha256 and approved_at, and installs_count}."""
    if not skill_ids:
        return {}
    rows = c.execute(
        "SELECT s.id, v.number, v.sha256, v.approved_at, "
        "(SELECT COUNT(*) FROM skill_installs i WHERE i.skill_id = s.id) AS installs_count "
        "FROM skills s LEFT JOIN skill_versions v ON v.id = s.latest_version_id "
        f"WHERE s.id IN ({','.join('?' * len(skill_ids))})",
        skill_ids,
    ).fetchall()
    return {r["id"]: r for r in rows}


def _holds(row, q):
    """Whether the row's name, description and function hold every word of `q`."""
    words = (q or "").lower().split()
    text = " ".join((row["name"], row["description"] or "", row["function"] or "")).lower()
    return all(word in text for word in words)


def _in_function(row, function):
    """Whether the row is under `function`: one of the known functions or `other` by its group, any other value as written."""
    want = (function or "").strip().lower()
    if not want:
        return True
    if want in bundles.FUNCTIONS or want == bundles.OTHER:
        return bundles.function_group(row["function"]) == want
    return (row["function"] or "").strip().lower() == want


def _function_counts(rows):
    """[{function, count}] of the rows per function, in the functions' order, `other` last, none that is empty."""
    counts = {}
    for row in rows:
        group = bundles.function_group(row["function"])
        counts[group] = counts.get(group, 0) + 1
    return [{"function": f, "count": counts[f]} for f in (*bundles.FUNCTIONS, bundles.OTHER) if counts.get(f)]


def _seen_bots(c, auth, who, bots):
    """The ids, of these bots, the caller may see: the rule the bots list keeps (backend/org_routes.py)."""
    ids = sorted({bot["id"] for bot in bots})
    if not ids:
        return set()
    access = auth.bot_accesses(c, who, ids)
    return {b for b in ids if access.get(b, auth.FULL)["see"]}


class _TemplateBots:
    """The provisioned bots made from each role and the ones of them the caller may see, read once per list."""

    def __init__(self, c, auth, who):
        self.c, self.auth, self.who, self._read = c, auth, who, None

    def of(self, entry):
        """The bots, made from a role that ships this skill, that the caller may see."""
        if self._read is None:
            by_template = SC.bots_by_template(self.c)
            seen = _seen_bots(self.c, self.auth, self.who, [bot for bots in by_template.values() for bot in bots])
            self._read = (by_template, seen)
        by_template, seen = self._read
        return [bot for bot in SC.bots_with(entry, by_template) if bot["id"] in seen]


def _installed_bots(c, skill_ids):
    """{skill id: the bots it is installed on}."""
    out = {}
    if skill_ids:
        for r in c.execute(
            "SELECT skill_id, target_id FROM skill_installs WHERE target_type='Bot' "
            f"AND skill_id IN ({','.join('?' * len(skill_ids))})",
            skill_ids,
        ):
            out.setdefault(r["skill_id"], set()).add(r["target_id"])
    return out


def _shipped_rows(template_bots, entries):
    """The list's rows of skills Tico ships that the directory does not have: on the provisioned bots made from a role
    that ships it and the caller may see (the first ON_CAP of them, `on_count` all of them)."""
    out = []
    for entry in entries:
        bots = template_bots.of(entry)
        out.append(
            {
                "id": None,
                "name": entry["name"],
                "description": entry["description"],
                "function": entry["function"],
                "source": "tico",
                "from_tico": True,
                "latest": None,
                "installs_count": 0,
                "on": [{"type": "Bot", **bot} for bot in bots[:ON_CAP]],
                "on_count": len(bots),
            }
        )
    return out


def _shipped_view(c, auth, who, store, entry, with_files):
    """A skill Tico ships: the roles that ship it, the provisioned bots made from them the caller may see, and its
    files (the copy of a role that has bots here, when roles ship different copies)."""
    names = SC.role_names(store.settings.catalog_dir)
    by_template = SC.bots_by_template(c)
    seen = _seen_bots(c, auth, who, SC.bots_with(entry, by_template))
    bots = [bot for bot in SC.bots_with(entry, by_template) if bot["id"] in seen]
    value = {
        "roles": [{"template": t, "name": names.get(t, t)} for t in entry["templates"]],
        "bots": [{"type": "Bot", **bot} for bot in bots],
        "bots_count": len(bots),
    }
    if with_files:
        value["files"] = SC.files(entry, with_bots=set(by_template), directory=store.settings.catalog_dir)
    return value


def propose(c, auth, who, body):
    """A new skill, or an update of one from `base_version` (or its latest). Replaces this proposer's pending proposal for the name."""
    files = [{"path": item.path, "content": item.content} for item in body.files]
    checked = validate_bundle(body.name, files)
    skill = _skill(c, body.name)
    base = None
    if body.base_version is not None:
        if not skill:
            raise Problem("validation", "A new skill has no version to base it on", 422)
        base = _version(c, skill["id"], body.base_version)
        if not base:
            raise Problem("not_found", f"{body.name} has no version {body.base_version}", 404)
    elif skill:
        base = _version_by_id(c, skill["latest_version_id"])
    if (
        skill
        and c.execute(
            "SELECT 1 FROM skill_versions WHERE skill_id=? AND sha256=?", (skill["id"], checked["sha256"])
        ).fetchone()
    ):
        raise Problem("unchanged", f"{body.name} already has this exact version", 409)
    if body.task_id and not H.task(c, body.task_id):
        raise Problem("not_found", "No such task", 404)
    source = body.source.model_dump(exclude_none=True) if body.source else {}
    kind = "bot" if H.is_bot(who.actor) else "person"
    if source.get("url"):
        kind = "url"
    source = {"kind": kind, **source}
    typ, ident = _actor(c, who)
    now = H.now()
    c.execute(
        "UPDATE skill_proposals SET status='withdrawn', updated_at=? WHERE name=? AND status='pending' AND proposed_by_type=? "
        "AND proposed_by_id=?",
        (now, body.name, typ, ident),
    )
    pid = _id("skp_")
    c.execute(
        "INSERT INTO skill_proposals (id, name, skill_id, base_version_id, sha256, files, description, source, note, status, "
        "proposed_by_type, proposed_by_id, task_id, screen_status, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?,?,'pending',?,?)",
        (
            pid,
            body.name,
            skill["id"] if skill else None,
            base["id"] if base else None,
            checked["sha256"],
            json.dumps(checked["files"], ensure_ascii=False),
            checked["description"],
            json.dumps(source, ensure_ascii=False),
            body.note,
            typ,
            ident,
            body.task_id,
            now,
            now,
        ),
    )
    H.event(
        c,
        who.actor,
        "skill.proposed",
        pid,
        {
            "name": body.name,
            "sha256": checked["sha256"],
            "update": bool(skill),
            "base_version": base["number"] if base else None,
        },
    )
    return {"proposal": _proposal_view(_proposal(c, pid))}


def _nothing_to_screen_with(c, auth, row, screen):
    """Whether this exact bundle is unscreened only because the server has no model to screen with: its pattern pass ran,
    and there is still no Gateway and no model of the team's own. A model that is set up but failed, or is at the spend
    cap, never counts: the screen is still owed."""
    return (
        row["screen_status"] == screen["status"] == "not_screened"
        and screen["reason"] == "unavailable"
        and screen["sha256"] == row["sha256"]
        and screen["base_version_id"] == row["base_version_id"]
        and not skill_screening.can_screen(c, auth.settings)
    )


def approve(c, auth, who, pid, acknowledged):
    """Admins only, as themselves: never an external agent on their token, their Assistant or Tico support. One
    transaction: the screened bundle must be this proposal's exact bundle, based on the skill's current version. On a
    server with no model to screen with, an admin's own `acknowledged` review stands in for the screen, and the
    `skill.approved` event says so."""
    if not (who.is_person_self() and _admin(auth, who)):
        raise Problem("forbidden", "Only an owner or an admin approves a skill, signed in as themselves", 403)
    row = _proposal(c, pid)
    if row["status"] != "pending":
        raise Problem("not_pending", f"This proposal is already {row['status']}", 409)
    skill = _skill(c, row["name"])
    current = skill["latest_version_id"] if skill else None
    screen = _latest_screening(c, pid)
    unscreened = bool(screen) and _nothing_to_screen_with(c, auth, row, screen)
    if unscreened and not acknowledged:
        raise Problem(
            "not_screened",
            "Nothing has screened this skill: no model is connected. Read every file, then acknowledge that to approve it",
            409,
        )
    if not unscreened and (
        row["screen_status"] != "screened"
        or not screen
        or screen["status"] != "screened"
        or screen["sha256"] != row["sha256"]
        or screen["base_version_id"] != row["base_version_id"]
    ):
        raise Problem("not_screened", "This exact version has not passed screening yet", 409)
    if row["base_version_id"] != current or screen["base_version_id"] != current:
        raise Problem("stale", "The skill has a newer version since this was screened: screen it again", 409)
    if (screen["risk"] == "high" or screen["verdict"] == "unsafe") and not acknowledged:
        raise Problem(
            "acknowledgement_required", "Screening rated this high risk or unsafe: say you have read it to approve", 422
        )
    if (
        skill
        and c.execute(
            "SELECT 1 FROM skill_versions WHERE skill_id=? AND sha256=?", (skill["id"], row["sha256"])
        ).fetchone()
    ):
        raise Problem("unchanged", f"{row['name']} already has this exact version", 409)
    now, approver = H.now(), H.actor_id(who.actor)
    # The job function the approved SKILL.md names, kept on the skill so the list never reads a version's files.
    function = bundles.function_of(_json(row["files"], []))
    if skill:
        skill_id = skill["id"]
        number = c.execute(
            "SELECT COALESCE(MAX(number), 0) + 1 FROM skill_versions WHERE skill_id=?", (skill_id,)
        ).fetchone()[0]
        # A person's version of a skill Tico retired brings it back, as theirs (backend/skill_library.py).
        c.execute(
            "UPDATE skills SET description=?, function=?, deleted_at=NULL, updated_at=? WHERE id=?",
            (row["description"], function, now, skill_id),
        )
    else:
        skill_id, number = _id("sk_"), 1
        c.execute(
            "INSERT INTO skills (id, name, description, function, latest_version_id, created_by_type, created_by_id, deleted_at, "
            "created_at, updated_at) VALUES (?,?,?,?,NULL,?,?,NULL,?,?)",
            (
                skill_id,
                row["name"],
                row["description"],
                function,
                row["proposed_by_type"],
                row["proposed_by_id"],
                now,
                now,
            ),
        )
    version_id = _id("skv_")
    c.execute(
        "INSERT INTO skill_versions (id, skill_id, number, sha256, files, description, proposal_id, approved_by_id, approved_at, "
        "created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (version_id, skill_id, number, row["sha256"], row["files"], row["description"], pid, approver, now, now),
    )
    c.execute("UPDATE skills SET latest_version_id=?, updated_at=? WHERE id=?", (version_id, now, skill_id))
    c.execute(
        "UPDATE skill_proposals SET status='approved', version_id=?, decided_by_id=?, decided_at=?, updated_at=? WHERE id=?",
        (version_id, approver, now, now, pid),
    )
    H.event(
        c,
        who.actor,
        "skill.approved",
        pid,
        {
            "name": row["name"],
            "version": number,
            "sha256": row["sha256"],
            **({"screened": False, "patterns": len(_json(screen["patterns"], []))} if unscreened else {}),
        },
    )
    return {
        "proposal": _proposal_view(_proposal(c, pid)),
        "version": {"number": number, "sha256": row["sha256"], "approved_at": now},
    }


def decline(c, auth, who, pid, reason):
    if not _admin(auth, who):
        raise Problem("forbidden", "Only an owner or an admin declines a skill", 403)
    row = _proposal(c, pid)
    if row["status"] != "pending":
        raise Problem("not_pending", f"This proposal is already {row['status']}", 409)
    now = H.now()
    c.execute(
        "UPDATE skill_proposals SET status='declined', decline_reason=?, decided_by_id=?, decided_at=?, updated_at=? WHERE id=?",
        (reason, H.actor_id(who.actor), now, now, pid),
    )
    H.event(c, who.actor, "skill.declined", pid, {"name": row["name"]})
    return {"proposal": _proposal_view(_proposal(c, pid))}


def withdraw(c, auth, who, pid):
    row = _proposal(c, pid)
    if not _mine(c, who, row):
        raise Problem("forbidden", "Only the one who proposed it withdraws it", 403)
    if row["status"] != "pending":
        raise Problem("not_pending", f"This proposal is already {row['status']}", 409)
    c.execute("UPDATE skill_proposals SET status='withdrawn', updated_at=? WHERE id=?", (H.now(), pid))
    return {"proposal": _proposal_view(_proposal(c, pid))}


def rescreen(c, auth, who, pid):
    row = _proposal(c, pid)
    if not (_admin(auth, who) or _mine(c, who, row)):
        raise Problem("forbidden", "Only an admin or the one who proposed it screens it again", 403)
    if row["status"] != "pending":
        raise Problem("not_pending", f"This proposal is already {row['status']}", 409)
    c.execute("UPDATE skill_proposals SET screen_status='pending', updated_at=? WHERE id=?", (H.now(), pid))
    return {"proposal": _proposal_view(_proposal(c, pid))}


def _reader(request, auth):
    who = request.state.identity
    auth.domain(who)
    if who.role not in PEOPLE_AND_BOTS:
        raise Problem("forbidden", "Skills are read by people and bots", 403)
    return who


router = api_routing.router()


# Fixed paths first: `skills/proposals`, `skills/installs` must not be read as a skill's name.
@router.post(
    "/api/v2/skills/proposals",
    status_code=201,
    **api_v2(
        "Skills",
        "proposeSkill",
        "Propose a skill or an update as its whole folder of text files; an admin approves it after screening",
        "SkillProposalResult",
    ),
)
def skill_propose(request: Request, deps: Injected, body: M.SkillPropose):
    """Propose a skill or an update: the whole folder as text files. A bot or a person may; an admin approves. The bundle is
    checked here (the same rules as `tico skill submit`), and screening follows before anyone can approve it."""
    auth = deps.auth
    mutate = deps.mutate
    who = _reader(request, auth)
    return mutate(request, body, lambda c: propose(c, auth, who, body))


@router.get(
    "/api/v2/skills/proposals",
    **api_v2(
        "Skills",
        "listSkillProposals",
        "Proposals waiting for an OK (status=all or a status for history): admins see all, anyone else their own",
        "SkillProposals",
    ),
)
def skill_proposals(request: Request, deps: Injected, status: str = Query(default="pending")):
    """The proposals waiting for an OK: admins see every one, anyone else their own. Newest first, at most 200. A
    decided proposal is history (an approved one is the skill's version); `status` names one to read it anyway,
    `all` every status."""
    store = deps.store
    auth = deps.auth
    who = _reader(request, auth)
    if status != "all" and status not in REVIEWED:
        raise Problem("validation", "status is pending, approved, declined, withdrawn or all", 422)
    with store.read() as c:
        clauses, args = [], []
        if status != "all":
            clauses.append("p.status=?")
            args.append(status)
        if not _admin(auth, who):
            typ, ident = _actor(c, who)
            clauses.append("p.proposed_by_type=? AND p.proposed_by_id=?")
            args.extend([typ, ident])
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = c.execute(_PROPOSAL_SQL + where + " ORDER BY p.created_at DESC LIMIT 200", args).fetchall()
        return {"proposals": [_proposal_view(dict(row)) for row in rows]}


@router.get(
    "/api/v2/skills/proposals/{pid}",
    **api_v2(
        "Skills",
        "getSkillProposal",
        "A proposal with its files, its diff, whether the skill moved on, and its latest screening",
        "SkillProposalDetail",
    ),
)
def skill_proposal(request: Request, deps: Injected, pid: str):
    """A proposal with its files, its diff against the version it was based on, whether the skill has moved on since (then
    `diff_latest` too), and its latest screening. Its proposer and admins only."""
    store = deps.store
    auth = deps.auth
    who = _reader(request, auth)
    with store.read() as c:
        row = _proposal(c, pid)
        if not (_admin(auth, who) or _mine(c, who, row)):
            raise Problem("forbidden", "Only an admin or the one who proposed it reads it", 403)
        proposal = dict(row)
        files = _json(row["files"], [])
        base = _version_by_id(c, row["base_version_id"])
        skill = _skill(c, row["name"])
        latest = _version_by_id(c, skill["latest_version_id"]) if skill else None
        stale = (skill["latest_version_id"] if skill else None) != row["base_version_id"]
        value = {
            "proposal": _proposal_view(proposal),
            "files": files,
            "diff": _diff(_json(base["files"], []) if base else [], files),
            "stale": stale,
            "screening": None,
            "can_approve_unscreened": False,
        }
        if stale:
            value["diff_latest"] = _diff(_json(latest["files"], []) if latest else [], files)
        screen = _latest_screening(c, pid)
        if screen:
            value["screening"] = _screening_view(screen)
            value["can_approve_unscreened"] = row["status"] == "pending" and _nothing_to_screen_with(
                c, auth, row, screen
            )
        return value


@router.post(
    "/api/v2/skills/proposals/{pid}/approve",
    **api_v2(
        "Skills",
        "approveSkillProposal",
        "Admins approve a screened proposal as the skill's next version",
        "SkillApproved",
    ),
)
def skill_approve(request: Request, deps: Injected, pid: str, body: M.SkillApprove):
    """An admin approves a screened proposal (409 not_screened or stale otherwise): the next version of the skill. With no
    model connected to screen it, `acknowledged` says the admin read every file, and approves it unscreened."""
    auth = deps.auth
    mutate = deps.mutate
    who = _reader(request, auth)
    return mutate(request, body, lambda c: approve(c, auth, who, pid, body.acknowledged))


@router.post(
    "/api/v2/skills/proposals/{pid}/decline",
    **api_v2(
        "Skills", "declineSkillProposal", "Admins decline a pending proposal with a reason", "SkillProposalResult"
    ),
)
def skill_decline(request: Request, deps: Injected, pid: str, body: M.SkillDecline):
    auth = deps.auth
    mutate = deps.mutate
    who = _reader(request, auth)
    return mutate(request, body, lambda c: decline(c, auth, who, pid, body.reason))


@router.post(
    "/api/v2/skills/proposals/{pid}/withdraw",
    **api_v2("Skills", "withdrawSkillProposal", "The proposer withdraws a pending proposal", "SkillProposalResult"),
)
def skill_withdraw(request: Request, deps: Injected, pid: str, body: M.Empty):
    auth = deps.auth
    mutate = deps.mutate
    who = _reader(request, auth)
    return mutate(request, body, lambda c: withdraw(c, auth, who, pid))


@router.post(
    "/api/v2/skills/proposals/{pid}/rescreen",
    **api_v2(
        "Skills",
        "rescreenSkillProposal",
        "Admins or the proposer send a pending proposal back to screening",
        "SkillProposalResult",
    ),
)
def skill_rescreen(request: Request, deps: Injected, pid: str, body: M.Empty):
    """Screen the proposal again (an admin or its proposer): approval waits for the new screen."""
    auth = deps.auth
    mutate = deps.mutate
    who = _reader(request, auth)
    return mutate(request, body, lambda c: rescreen(c, auth, who, pid))


@router.get(
    "/api/v2/skills/installs",
    **api_v2(
        "Skills",
        "listSkillInstalls",
        "The installs of one bot or person, with what is wanted and what is staged there",
    ),
)
def skill_installs(request: Request, deps: Injected, target_type: str = Query(...), target_id: str = Query(...)):
    """The installs of one bot or person, with what is wanted and what is staged there."""
    store = deps.store
    auth = deps.auth
    who = _reader(request, auth)
    if target_type not in ("Bot", "Human"):
        raise Problem("validation", "target_type is Bot or Human", 422)
    with store.read() as c:
        if target_type == "Bot":
            bot = H.resolve_bot(c, target_id)
            if not bot:
                raise Problem("not_found", "No such bot", 404)
            target_id = bot["id"]
            auth.require_see(c, who, target_id)
        elif not _may_see(c, auth, who, "Human", target_id):
            raise Problem("forbidden", "Only that person or an admin sees their installs", 403)
        return [
            _install_view(row) for row in _installs(c, "i.target_type=? AND i.target_id=?", (target_type, target_id))
        ]


@router.delete(
    "/api/v2/skills/installs/{iid}",
    **api_v2(
        "Skills",
        "uninstallSkill",
        "Take a skill off a bot or person, with the rights to install it",
        "SkillUninstalled",
    ),
)
def skill_uninstall(request: Request, deps: Injected, iid: str):
    """Take a skill off a bot or person: the same rights as installing it."""
    auth = deps.auth
    mutate = deps.mutate
    who = _reader(request, auth)

    def work(c):
        row = _row(c, "SELECT * FROM skill_installs WHERE id=?", (iid,))
        if not row:
            raise Problem("not_found", "No such install", 404)
        _target(c, auth, who, row["target_type"], row["target_id"])
        c.execute("DELETE FROM skill_installs WHERE id=?", (iid,))
        H.event(
            c,
            who.actor,
            "skill.uninstalled",
            iid,
            {"target_type": row["target_type"], "target_id": row["target_id"]},
        )
        return {"id": iid, "deleted": True}

    return mutate(request, M.Empty(), work)


@router.get(
    "/api/v2/skills",
    **api_v2(
        "Skills",
        "listSkills",
        "Every skill the company has, the directory's and the ones Tico ships with its roles, by job function and words",
        "SkillList",
    ),
)
def skills_list(
    request: Request,
    deps: Injected,
    q: str = Query(default="", max_length=200, description="Words the name, description or function holds"),
    function: str = Query(
        default="", max_length=80, description="One job function, or `other` for any other value or none"
    ),
):
    """Every skill the company has, one row per name: the directory's (each with its latest approved version, how
    many installs it has and the first few of them the caller may see, `on`) and the ones Tico ships in its role
    templates (`source: tico`, on the bots made from those roles). `from_tico` marks Tico's own: its library's
    (backend/skill_library.py) while its latest version is Tico's. One of those that a role also ships is on its
    installs and on those bots (`on_count` both, each bot once); the company's own skill of a shipped name is on its
    installs only. `q` keeps the rows whose name, description and function hold every word; `function`
    keeps one job function. `functions` counts the rows `q` keeps, per function."""
    store = deps.store
    auth = deps.auth
    who = _reader(request, auth)
    shipped = SC.shipped(store.settings.catalog_dir)
    with store.read() as c:
        # Every name is searched and counted; only the first LIST_CAP the filter keeps get their versions and installs.
        names = c.execute(
            "SELECT s.id, s.name, s.description, s.function, " + _FROM_TICO + " AS from_tico FROM skills s "
            "LEFT JOIN skill_versions v ON v.id = s.latest_version_id WHERE s.deleted_at IS NULL ORDER BY s.name"
        ).fetchall()
        directory = [
            {
                "id": r["id"],
                "name": r["name"],
                "description": r["description"],
                "function": r["function"] or (shipped[r["name"]]["function"] if r["name"] in shipped else None),
                "source": "directory",
                "from_tico": bool(r["from_tico"]),
            }
            for r in names
        ]
        listed = {r["name"] for r in names}
        directory = [row for row in directory if _holds(row, q)]
        extra = [entry for name, entry in shipped.items() if name not in listed and _holds(entry, q)]
        template_bots = _TemplateBots(c, auth, who)
        found = sorted(directory + _shipped_rows(template_bots, extra), key=lambda row: row["name"])
        kept = [row for row in found if _in_function(row, function)]
        ids = [row["id"] for row in kept if row["source"] == "directory"][:LIST_CAP]
        details = _directory_details(c, ids)
        on = _installed_on(c, auth, who, ids)
        shown = set(ids)
        # The bots made from a role that ships a directory skill have it too (backend/skill_catalog.py).
        # The bots made from a role that ships a skill Tico's own directory row holds have it too
        # (backend/skill_catalog.py); the company's own skill of that name is another skill, on its installs only.
        merged = [row for row in kept if row["id"] in shown and row["from_tico"] and row["name"] in shipped]
        installed = _installed_bots(c, [row["id"] for row in merged])
        out = []
        for row in kept:
            if row["source"] == "directory":
                if row["id"] not in shown:
                    continue
                r = details[row["id"]]
                row["latest"] = (
                    {"number": r["number"], "sha256": r["sha256"], "approved_at": r["approved_at"]}
                    if r["number"] is not None
                    else None
                )
                row["installs_count"] = row["on_count"] = r["installs_count"]
                row["on"] = on.get(row["id"], [])
                if row["from_tico"] and row["name"] in shipped:
                    has = installed.get(row["id"], set())
                    bots = [b for b in template_bots.of(shipped[row["name"]]) if b["id"] not in has]
                    row["on"] = (row["on"] + [{"type": "Bot", **bot} for bot in bots])[:ON_CAP]
                    row["on_count"] += len(bots)
            out.append(row)
    return {"skills": out, "functions": _function_counts(found)}


@router.get(
    "/api/v2/skills/{name}",
    **api_v2(
        "Skills",
        "getSkill",
        "One skill: its versions and the installs the caller may see, or the roles and bots of one Tico ships",
        "SkillDetail",
    ),
)
def skill_detail(request: Request, deps: Injected, name: str):
    """One skill: its versions (no files) and the installs the caller may see. One Tico ships also has `shipped`: the
    roles that ship it and the bots made from them the caller may see, and its files when the directory has no
    version of it."""
    store = deps.store
    auth = deps.auth
    who = _reader(request, auth)
    entry = SC.shipped(store.settings.catalog_dir).get(name)
    with store.read() as c:
        skill = None if name in bundles.RESERVED else _skill(c, name)
        skill = None if skill and skill["deleted_at"] else skill  # retired (backend/skill_library.py): not listed
        extra = {"shipped": _shipped_view(c, auth, who, store, entry, with_files=not skill)} if entry else {}
        if not skill:
            if not entry:
                raise Problem("not_found", f"No skill named {name}", 404)
            return {
                "skill": {
                    "id": None,
                    "name": name,
                    "description": entry["description"],
                    "function": entry["function"],
                    "source": "tico",
                    "from_tico": True,
                    "latest": None,
                },
                "versions": [],
                "installs": [],
                **extra,
            }
        versions = c.execute(
            "SELECT * FROM skill_versions WHERE skill_id=? ORDER BY number DESC", (skill["id"],)
        ).fetchall()
        latest = _version_by_id(c, skill["latest_version_id"])
        installs = [
            _install_view(row)
            for row in _installs(c, "i.skill_id=?", (skill["id"],))
            if _may_see(c, auth, who, row["target_type"], row["target_id"])
        ]
        return {
            "skill": {
                "id": skill["id"],
                "name": skill["name"],
                "description": skill["description"],
                "function": skill["function"] or (entry["function"] if entry else None),
                "source": "directory",
                "from_tico": _from_tico(c, skill),
                "latest": _version_view(latest) if latest else None,
            },
            "versions": [_version_view(row) for row in versions],
            "installs": installs,
            **extra,
        }


@router.get(
    "/api/v2/skills/{name}/versions/{number}",
    **api_v2("Skills", "getSkillVersion", "One approved version of a skill, with its files", "SkillVersionResult"),
)
def skill_version(request: Request, deps: Injected, name: str, number: int):
    """One approved version, with its files."""
    store = deps.store
    auth = deps.auth
    _reader(request, auth)
    with store.read() as c:
        skill = _skill_or_404(c, name)
        version = _version(c, skill["id"], number)
        if not version:
            raise Problem("not_found", f"{name} has no version {number}", 404)
        return {"skill": name, "version": _version_view(version, with_files=True)}


@router.post(
    "/api/v2/skills/{name}/installs",
    **api_v2("Skills", "installSkill", "Install a skill for one bot or person, at the latest version or pinned to one"),
)
def skill_install(request: Request, deps: Injected, name: str, body: M.SkillInstall):
    """Install a skill for one bot or person, latest or pinned to a version. Explicit only: nothing reaches later joiners."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = _reader(request, auth)

    def work(c):
        return _install_view(
            _install_row(
                c,
                _install(
                    c,
                    auth,
                    who,
                    _skill_or_404(c, name),
                    body.target_type,
                    body.target_id,
                    body.version_policy,
                    body.pinned_version,
                    SC.shipped_to(c, store.settings.catalog_dir),
                ),
            )
        )

    return mutate(request, body, work)


@router.post(
    "/api/v2/skills/{name}/installs/bulk",
    **api_v2("Skills", "installSkillForTargets", "Install a skill for several bots or people at once, all or nothing"),
)
def skill_install_bulk(request: Request, deps: Injected, name: str, body: M.SkillInstallBulk):
    """Install for several targets at once, all or nothing: each target is checked before any row is written. A bot
    whose role already ships a skill of this name is left out (`left_out`): it has it in its repository."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    who = _reader(request, auth)

    def work(c):
        skill = _skill_or_404(c, name)
        from_role = SC.shipped_to(c, store.settings.catalog_dir)
        left_out = []
        ids = [
            _install(
                c,
                auth,
                who,
                skill,
                t.target_type,
                t.target_id,
                body.version_policy,
                body.pinned_version,
                from_role,
                left_out,
            )
            for t in body.targets
        ]
        return {
            "installs": [_install_view(_install_row(c, install_id)) for install_id in dict.fromkeys(ids) if install_id],
            "left_out": left_out,
        }

    return mutate(request, body, work)
