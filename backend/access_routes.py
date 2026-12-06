"""Access routes: limits, rules, allow list, owner transfer, owner email."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import invites
from .store import P

from . import access as Access
from .store import H
from . import models as M
from .store import Problem
from .auth import OPERATOR_SQL, not_in_person
from fastapi import Request
from . import api_routing
from . import key_grants
from . import page_owners
from . import page_chat_cards
from . import secret_drop
from . import team_rules
from . import views
from .deps import Injected


@dataclass(frozen=True)
class Services:
    admin_only: Callable[..., Any]  # create_app's checks: (who, what) raises unless the caller is an owner or admin,
    owner_only: Callable[..., Any]  # or the owner
    delegated_identity: Callable[..., Any]
    propose_card: Callable[..., Any]
    risky: Callable[..., Any]


def wire(
    app: Any,
    *,
    admin_only: Callable[..., Any],
    owner_only: Callable[..., Any],
    delegated_identity: Callable[..., Any],
    propose_card: Callable[..., Any],
    risky: Callable[..., Any],
) -> None:
    app.state.access_routes_services = Services(
        admin_only=admin_only,
        owner_only=owner_only,
        delegated_identity=delegated_identity,
        propose_card=propose_card,
        risky=risky,
    )


def _services(request: Request) -> Services:
    return request.app.state.access_routes_services


def _again(auth: Any, gate: Callable[..., Any], who: Any, what: str) -> Callable[[Any], None]:
    """The route's owner or admin check again under the write's lock, on the role as stored now (Auth.fresh_identity):
    a request that authenticated before a transfer or a demotion changes nothing."""
    return lambda c: gate(auth.fresh_identity(c, who), what)


# create_app includes this router, then account_routes' (backend/account_routes.py), then adds org_routes'.
router = api_routing.router()


@router.put("/api/v2/access/limits")
def access_limits(request: Request, body: M.AccessLimits, deps: Injected):
    """How many active bots one member may have. Owners and admins."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    settings = deps.settings
    admin_only = _services(request).admin_only
    who = request.state.identity
    admin_only(who, "sets the bot limit")

    def work(c):
        stored = Access._load_json(c, Access.ACCESS) or {}
        before = Access.load_access(c, settings)
        Access._store(c, Access.ACCESS, {**before, **stored, "member_bot_limit": body.member_bot_limit})
        H.event(
            c,
            who.actor,
            "access.limits_updated",
            "",
            {"before": before["member_bot_limit"], "after": body.member_bot_limit},
        )
        return {"member_bot_limit": body.member_bot_limit}

    result = mutate(request, body, work, check=_again(auth, admin_only, who, "sets the bot limit"))
    with store.read() as c:
        auth.sync_access(c)
    return result


def _direct_human_owner_only(owner_only: Callable[..., Any], who: Any, what: str) -> None:
    """Direct signed-in human owner only: never a personal token, delegated bot, Confirm card, or Tico Support."""
    owner_only(who, what)
    if who.via or who.via_token or who.support:
        raise Problem(
            "forbidden",
            "Clearing a retired rule override requires the owner signed in directly in a browser",
            403,
        )


def _clears_retired(dumped: dict[str, Any]) -> bool:
    return bool(dumped.get("clear_retired")) or any(dumped.get(k) is True for k in team_rules.RETIRED_KEYS)


@router.put("/api/v2/access/rules")
def access_rules(request: Request, body: M.AccessRules, deps: Injected):
    """Turn the company's rules off, or back on (backend/team_rules.py). The owner; an admin may change only
    the rules in `team_rules.ADMIN_RULES` (Stale ticket review, Start fresh when the topic changes)."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    admin_only = _services(request).admin_only
    owner_only = _services(request).owner_only
    who = request.state.identity
    dumped = body.model_dump()
    sent = {name for name, value in dumped.items() if value is not None}
    if _clears_retired(dumped):
        gate = lambda w, what: _direct_human_owner_only(owner_only, w, what)
        what = "clears a retired rule override"
    elif sent and sent <= set(team_rules.ADMIN_RULES):
        gate, what = admin_only, "changes " + ", ".join(sorted(sent))
    else:
        gate, what = owner_only, "changes the team's rules"
    gate(who, what)
    # A retry matches its receipt as the release that saved it hashed the body. Since the rename an old name
    # (team_rules.OLD_NAMES) was read as the new one, so it hashes under the new name; pre-rename retries hashed the
    # old names, and pre-Wave-3b retries hashed AccessRules without the newly added None fields (Should-fix 7).
    legacy = {new: old for old, new in team_rules.OLD_NAMES.items()}
    new_fields = ("delegated_bots_direct", "members_add_bots_and_keys", "clear_retired")
    fingerprint = {k: v for k, v in dumped.items() if k not in team_rules.OLD_NAMES}
    for old, new in team_rules.OLD_NAMES.items():
        if fingerprint[new] is None:
            fingerprint[new] = dumped[old]
    wave3b = dict(fingerprint)
    fingerprint = {k: v for k, v in fingerprint.items() if k not in new_fields or v is not None}

    class _RulesReceipt:
        def model_dump(self):
            return fingerprint

    def work(c):
        saved = team_rules.save(c, who.actor, dumped)
        return {
            **saved,
            "company_rules": team_rules.company_rules(c),
            "retired_overrides": team_rules.retired_overrides(c),
        }

    def _rules_retry_body(c, _result):
        from . import store as store_mod

        candidates = (
            {legacy.get(k, k): v for k, v in fingerprint.items()},
            {legacy.get(k, k): v for k, v in wave3b.items()},
        )
        key = request.headers.get("idempotency-key") or ""
        if key:
            row = c.execute(
                "SELECT request_hash FROM idempotency WHERE binding IS NULL AND operation='/api/v2/access/rules' AND key=?",
                (key,),
            ).fetchone()
            if row:
                for cand in candidates:
                    if row["request_hash"] == store_mod.digest(store_mod.encode(cand)):
                        return cand
        return candidates[0]

    result = mutate(
        request,
        _RulesReceipt(),
        work,
        check=_again(auth, gate, who, what),
        retry_body=_rules_retry_body,
    )
    with store.read() as c:
        auth.sync_access(c)  # who is a credential administrator follows the rule
    return result


@router.delete("/api/v2/access/rules/retired/{key}")
def access_rules_clear_retired(request: Request, key: str, deps: Injected):
    """Explicitly clear one retired restrictive rule override (`admin_credentials`, `admin_sql`, `member_tokens`).
    Direct signed-in owner only (never delegated bots, Confirm cards, personal tokens, or Tico Support)."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    owner_only = _services(request).owner_only
    who = request.state.identity
    gate = lambda w, what: _direct_human_owner_only(owner_only, w, what)
    gate(who, "clears a retired rule override")

    def work(c):
        saved = team_rules.clear_retired_override(c, who.actor, key)
        return {
            "rules": saved,
            "company_rules": team_rules.company_rules(c),
            "retired_overrides": team_rules.retired_overrides(c),
        }

    result = mutate(
        request,
        M.Empty(),
        work,
        check=_again(auth, gate, who, "clears a retired rule override"),
    )
    with store.read() as c:
        auth.sync_access(c)
    return result


@router.get("/api/v2/page-owners")
def page_owners_read(request: Request, deps: Injected):
    """Each page's owner, the bot its Chat opens (backend/page_owners.py). Anyone on the team reads it; `can_change`
    says whether the reader may change one (the owner or an admin, as PUT checks)."""
    store = deps.store
    auth = deps.auth
    with store.read() as c:
        return {"pages": page_owners.read(c), "can_change": auth.bot_admin(request.state.identity)}


@router.get("/api/v2/secret-rules")
def secret_rules_read(request: Request):
    """The Tools chat's key detector rules (backend/secret_rules.json), which the page runs on a paste before it
    reaches the text box; the server runs the same ones (backend/secret_drop.py). Anyone on the team reads it."""
    return secret_drop.rules()


@router.post("/api/v2/tools-chat/proposals")
def key_grant_propose(request: Request, body: M.KeyGrantProposal, deps: Injected):
    """The Tools owner's proposal for keys a person dropped in its chat: the server checks each row (a key saved
    there, a tool, a level, named bots: never the owner, every bot or every computer) and posts the card
    (backend/key_grants.py). Only the Tools page's owner bot."""
    mutate = deps.mutate
    who = request.state.identity
    rows = [r.model_dump() for r in body.rows]
    return mutate(request, body, lambda c: key_grants.propose(c, who, body.thread_id, rows, body.note))


@router.post("/api/v2/tools-chat/proposals/{message_id}/grant")
def key_grant_grant(request: Request, message_id: str, body: M.KeyGrantGrant, deps: Injected):
    """Grant on the card: exactly the rows kept, then each tool's check; the card with a result per row. A
    credential administrator in that chat."""
    store = deps.store
    return key_grants.grant(
        store, request.app.state.vault, request.state.identity, message_id, body.keep, body.seen, body.positions
    )


@router.post("/api/v2/page-chat/cards")
def page_chat_card(request: Request, body: M.PageChatCard, deps: Injected):
    """A page's owner bot proposes a card to a person who just wrote to it from that page: Goals' list of goals,
    made only on the person's Confirm, as them (backend/page_chat_cards.py). 403 for any other caller."""
    auth = deps.auth
    mutate = deps.mutate
    settings = deps.settings
    who = request.state.identity
    rows = [r.model_dump() for r in body.rows]
    return mutate(
        request,
        body,
        lambda c: page_chat_cards.propose(c, settings, auth, who, body.page, body.for_person, rows, request.app.routes),
    )


@router.put("/api/v2/page-owners/{page}")
def page_owner_set(request: Request, page: str, body: M.PageOwnerSet, deps: Injected):
    """Set or clear a page's owner. The owner or an admin; the page follows at its next load."""
    auth = deps.auth
    mutate = deps.mutate
    admin_only = _services(request).admin_only
    who = request.state.identity
    admin_only(who, "changes a page's owner")
    return mutate(
        request,
        body,
        lambda c: page_owners.save(c, who.actor, page, body.bot),
        check=_again(auth, admin_only, who, "changes a page's owner"),
    )


@router.put("/api/v2/access/allow")
def access_allow_save(request: Request, body: M.AccessAllowUpdate, deps: Injected):
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    settings = deps.settings
    owner_only = _services(request).owner_only
    who = request.state.identity
    owner_only(who, "changes who may sign in")

    def work(c):
        before, after = Access.save_access(c, who.actor, body.model_dump(), H.now(), settings=settings)
        H.event(
            c,
            who.actor,
            "access.allow_updated",
            "",
            {
                "before": {k: before[k] for k in ("allowed", "allowed_domains", "revision")},
                "after": {k: after[k] for k in ("allowed", "allowed_domains", "revision")},
            },
        )
        return {
            "revision": after["revision"],
            "allowed": after["allowed"],
            "allowed_domains": after["allowed_domains"],
        }

    result = mutate(request, body, work, check=_again(auth, owner_only, who, "changes who may sign in"))
    with store.read() as c:
        auth.sync_access(c)
    return result


@router.post("/api/v2/access/owner")
def access_owner_transfer(request: Request, body: M.OwnerTransfer, deps: Injected):
    """Hand ownership to another active person. It takes effect with this commit."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    settings = deps.settings
    owner_only = _services(request).owner_only
    who = request.state.identity
    owner_only(who, "transfers ownership")

    def work(c):
        owner = Access.load_owner(c, settings)
        record = Access.transfer(
            c,
            who.actor,
            views.roster(c),
            owner,
            body.person,
            expected_revision=body.expected_revision,
            previous_bot_admin=body.previous_owner_bot_admin,
            now=H.now(),
            settings=settings,
        )
        return {"owner": record["email"], "revision": record["revision"]}

    result = mutate(request, body, work, check=_again(auth, owner_only, who, "transfers ownership"))
    with store.read() as c:
        auth.sync_access(c)
    return result


@router.post("/api/v2/access/owner/email")
def access_owner_email(request: Request, body: M.OwnerEmailChange, deps: Injected):
    """The owner changes their own sign-in address in place: the same person, every copy of the address at once.
    Signed in as themselves only: not through an API token, Agent Ops or the Assistant. From this commit on, the old
    address no longer signs in (docs/people.md, Change the owner's sign-in email)."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    settings = deps.settings
    owner_only = _services(request).owner_only
    who = request.state.identity
    owner_only(who, "changes the owner's sign-in email")
    if who.via_token or who.via:
        raise Problem("forbidden", "Change the owner's sign-in email from a signed-in browser, as yourself", 403)
    if body.email.strip().lower() != body.confirm_email.strip().lower():
        raise Problem("email", "The two addresses do not match", 422)

    def work(c):
        record = Access.change_owner_email(
            c,
            who.actor,
            views.roster(c),
            Access.load_owner(c, settings),
            body.email,
            expected_revision=body.expected_revision,
            now=H.now(),
            settings=settings,
        )
        return {"owner": record["email"], "revision": record["revision"], "person": H.actor_id(who.actor)}

    result = mutate(request, body, work)
    with store.read() as c:
        auth.sync_access(c)
    return result


# The roster's own routes (add, invite, password, leaving, edit): create_app includes them where register_people stood,
# before `router`.
people_router = api_routing.router()


@people_router.post("/api/v2/access/humans")
def access_person_add(request: Request, body: M.AccessPersonAdd, deps: Injected):
    """Add a person to the roster and the sign-in allow list. An owner or admin may add anyone; a member only
    a coworker in the company's email domain (and only if `add_people` is on for them). Agent Ops adds a coworker in the
    Team's domain at once; an owner or admin may also add someone outside it."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    settings = deps.settings
    delegated_identity = _services(request).delegated_identity
    caller = request.state.identity
    auth.domain(caller)

    def work(c):
        who = delegated_identity(c, caller, body.on_behalf_of) if body.on_behalf_of else caller
        if who.role not in ("owner", "human"):
            raise Problem("forbidden", "Only people add people", 403)
        who = auth.fresh_identity(c, who)  # the role as stored now, under the write's lock
        email = Access._valid_email(body.email)
        roster = views.roster(c)
        domains_ = Access.company_domains(c, settings, auth.owner_email)
        Access.check_may_add(
            c, settings, P.person(H.actor_id(who.actor), roster), auth.company_role(who), email, domains_
        )
        # Guard S2 + Blocker 6: setting `reports_to` on coworker creation grants org-chain authority, so it requires
        # Owner/Admin (non-Support), and bots/delegated callers require a Confirm card.
        reports_to = str(body.reports_to or "").strip()
        if reports_to:
            if not ((who.role == "owner" or auth.bot_admin(who)) and not who.support):
                raise Problem("forbidden", "Only the owner or an Admin can set who a person reports to", 403)
            if caller.role == "bot" or not_in_person(who, tap=True):
                raise Problem(
                    "forbidden",
                    "Setting who a person reports to requires a Confirm card from an owner or Admin",
                    403,
                )
        updated_roster, row = Access.add_person(
            c,
            who.actor,
            roster,
            name=body.name,
            email=email,
            title=body.title,
            team=body.team,
            reports_to=body.reports_to,
        )
        assert row is not None  # add_person returns the person it added
        if reports_to:
            Access.record_reports_to_change(
                c,
                actor=who.actor,
                pid=row["id"],
                old_boss="",
                new_boss=reports_to,
                roster=updated_roster,
                via=who.via or None,
                assistant_bot=settings.assistant_bot,
            )
        return {"person": row["id"], "email": email, "name": row["name"]}

    result = mutate(request, body, work)
    with store.read() as c:
        auth.sync_access(c)
    return result


@people_router.post("/api/v2/access/humans/{pid}/invite")
def access_person_invite(request: Request, pid: str, body: M.Empty, deps: Injected):
    """Owners and admins send someone on the roster an invite from Tico's own sign-in mail (backend/invites.py),
    never the company's mailbox; a refusal says why, so the owner can tell the person themselves."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    admin_only = _services(request).admin_only
    who = request.state.identity
    admin_only(who, "sends invites")
    invites.request_key(request)
    with store.read() as c:
        person = P.person(pid, views.roster(c))
    if not person or person.get("hidden"):
        raise Problem("not_found", "Person not found", 404)
    invites.once(store, auth, settings, who, request, body, person)
    at = invites.record_send(store, who, request, pid)  # a repeat answers the time its own send recorded
    return {"person": pid, "invited_at": at}


@people_router.post("/api/v2/access/humans/{pid}/password")
def access_person_password(request: Request, pid: str, body: M.Empty, deps: Injected):
    """Owners and admins make someone on the roster a Tico account with a generated password (backend/invites.py
    `make_password`), answered once. Not `mutate`: its request cache would keep the password. Nothing else keeps
    it either; the event says only that an account was made."""
    store = deps.store
    auth = deps.auth
    settings = deps.settings
    admin_only = _services(request).admin_only
    who = request.state.identity
    admin_only(who, "makes accounts")
    invites.request_key(request)
    with store.read() as c:
        person = P.person(pid, views.roster(c))
    if not person or person.get("hidden"):
        raise Problem("not_found", "Person not found", 404)
    if pid == H.actor_id(who.actor):
        raise Problem("password_self", "You already sign in here", 422)
    password = invites.make_password(store, auth, settings, who, request, body, person)
    with store.transaction() as c:
        H.event(c, who.actor, "person.account_created", pid, {})
    return {"person": pid, "email": person["email"], "password": password}


@people_router.get("/api/v2/humans/{pid}/leaving")
def person_leaving(request: Request, pid: str, deps: Injected):
    """What removing this person would do, changing nothing: the plans that go and the bots on each, the reports
    that move and to whom, their open tasks and asks, their message bot and the groups they lead
    (backend/leaving.py). Owners and admins, and an agent acting for one; Remove itself stays the owner's press."""
    store = deps.store
    auth = deps.auth
    admin_only = _services(request).admin_only
    who = request.state.identity
    with store.read() as c:
        if who.role == "bot":
            # A bot reads it for the person it works for: its operator, who must be the owner or an admin.
            auth.domain(who)
            row = c.execute(OPERATOR_SQL, (H.actor_id(who.actor),)).fetchone()
            try:
                boss = auth.identity_for_actor(c, "human:" + row["owner_id"]) if row and row["owner_id"] else None
            except Problem:
                boss = None
            if not boss or not auth.bot_admin(boss):
                raise Problem("forbidden", "Only an owner's or an admin's bot sees what removing someone moves", 403)
        else:
            admin_only(who, "sees what removing someone moves")
        roster = views.roster(c)
        person = P.person(pid, roster)
        if not person or person.get("hidden"):
            raise Problem("not_found", "Person not found", 404)
        from . import leaving

        return leaving.preview(c, roster, pid)


@people_router.post("/api/v2/access/humans/{pid}")
@people_router.post("/api/v2/access/people/{pid}", deprecated=True)  # a kept old spelling (backend/legacy_spellings.py)
def access_person_edit(request: Request, pid: str, body: M.AccessPersonEdit, deps: Injected):
    """Owners and admins edit a person, including what a member may do (create bots, add people). Only an
    owner makes or removes an admin. Through Agent Ops, a role or add_people change is a Confirm card."""
    store = deps.store
    auth = deps.auth
    mutate = deps.mutate
    settings = deps.settings
    admin_only = _services(request).admin_only
    delegated_identity = _services(request).delegated_identity
    propose_card = _services(request).propose_card
    risky = _services(request).risky
    caller = request.state.identity
    auth.domain(caller)

    def work(c):
        who = delegated_identity(c, caller, body.on_behalf_of) if body.on_behalf_of else caller
        who = auth.fresh_identity(c, who)  # the role and the Admins as stored now, under the write's lock
        admin_only(who, "edits people here")
        if body.left:
            raise Problem("forbidden", "Mark someone as left from their profile, which also ends their tokens", 422)
        if body.left is False and who.support:
            raise Problem("forbidden", "Support sessions cannot restore reporting lines", 403)
        roles = body.role is not None or body.bot_admin is not None
        if roles and who.role != "owner":
            raise Problem("forbidden", "Only an owner makes or removes admins", 403)
        if body.sign_in is not None:
            if pid == H.actor_id(who.actor):
                raise Problem("forbidden", "You cannot turn off your own sign-in", 403)
            target = H.human(c, pid) or {}
            if who.role != "owner" and str(target.get("email") or "").lower() in auth.bot_admins:
                raise Problem("forbidden", "Only an owner turns an admin's sign-in on or off", 403)
        # A role, add_people, sign-in, restore (`left=False`, which moves reports back), or a message bot is authority;
        # an email rewrites who is an Admin, and a team is an access audience: each needs the requester's own click through Agent Ops.
        if (
            roles
            or any(
                getattr(body, k) is not None
                for k in ("add_people", "sign_in", "email", "team", "inbox_bot", "mailbox", "left")
            )
        ) and risky(who):
            changes = body.model_dump(exclude_none=True, exclude={"on_behalf_of"})
            return propose_card(
                c,
                who,
                "POST",
                "/api/v2/access/humans/" + pid,
                changes,
                "Change " + ", ".join(changes) + " for " + ((H.human(c, pid) or {}).get("name") or pid),
            )
        roster, lists = views.roster(c), Access.load_access(c, settings)
        row, admins, changed = Access.edit_person(c, who.actor, roster, pid, body, lists, auth.owner_email)
        if changed.get("sign_in") is False:
            c.execute("DELETE FROM oidc_sessions WHERE human=?", (pid,))  # open browsers are signed out now
        if changed.get("team"):
            from . import groups

            groups.leads_follow(c, "person:" + pid)  # a lead who left its group leads it no more
        if admins != lists["admins"]:
            Access.save_access(
                c,
                who.actor,
                {"expected_revision": lists["revision"]},
                H.now(),
                bot_admins=admins,
                settings=settings,
            )
        H.event(c, who.actor, "person.access_edited", pid, changed)
        # A restore says what came back and what the person must reconnect (backend/leaving.py).
        return {"person": row["id"], **({"restored": changed["back"]} if "back" in changed else {})}

    result = mutate(request, body, work)
    with store.read() as c:
        auth.sync_access(c)
    return result
