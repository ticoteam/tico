"""A person's quiet queue of imported meetings, before sharing with the Team."""

from typing import Literal

from fastapi import Request
from pydantic import Field, StrictBool

from backend import api_routing, media, models as M
from . import meetings
from backend.store import H, Problem, encode
from backend.views import human_only
from backend.api_contract import api_v2
from backend.deps import Injected
from ....api_answers.meetings import MeetingReviewList, MeetingReviewPreferences, ReviewedMeeting


class Review(M.Contract):
    action: Literal['approve', 'dismiss', 'restore']
    private: StrictBool | None = None
    # A bot to hand the meeting to once it is shared, as Send does ("auto" routes it).
    send_to: str | None = Field(default=None, min_length=1, max_length=200)
    # Who may read it once shared: the Team, or only its participants. Older Ticos refuse
    # the field, so a client asking for participants only never shares it wider by mistake.
    audience: Literal['team', 'participants', 'private'] | None = None


def participants_of(c, rid, record):
    """The person it is filed for, and whoever (human or `guest:<email>`) was added to or joined the live meeting.

    When no linked live meeting exists (e.g. an imported meeting), preserves stored `guest:<email>` entries from
    `audience_emails` so default approval never drops existing guest grants.
    """
    from backend import visibility

    emails = {record['owner'].lower()}
    live_ids = [row[0] for row in c.execute('SELECT id FROM live_meetings WHERE imported_meeting_id=?', (rid,))]
    for live in live_ids:
        for (actor,) in c.execute(
            'SELECT actor FROM live_meeting_humans WHERE meeting_id=? UNION '
            'SELECT actor FROM live_meeting_access WHERE meeting_id=?',
            (live, live),
        ):
            if H.is_human(actor):
                emails.add(((H.human(c, H.actor_id(actor)) or {}).get('email') or '').lower())
            elif visibility.is_guest_actor(actor):
                addr = visibility.guest_email(actor)
                if addr:
                    emails.add('guest:' + addr)
    if not live_ids:
        meta = record.get('metadata') if isinstance(record.get('metadata'), dict) else {}
        for entry in meta.get('audience_emails') or record.get('audience_emails') or ():
            if visibility.is_guest_actor(entry):
                addr = visibility.guest_email(entry)
                if addr:
                    emails.add('guest:' + addr)
    return sorted(emails - {''})


def restrict_source(c, who, rid):
    """Participants only covers the live room it came from too: whoever joined keeps access, the rest of the Team
    loses it."""
    from . import live_meetings

    for (live,) in c.execute(
        'SELECT id FROM live_meetings WHERE imported_meeting_id=? AND visibility<>?', (rid, 'private')
    ).fetchall():
        c.execute(
            'INSERT OR IGNORE INTO live_meeting_access(meeting_id,actor,added_by,added_at) '
            'SELECT meeting_id,actor,?,? FROM live_meeting_humans WHERE meeting_id=?',
            (who.actor, H.now(), live),
        )
        c.execute('UPDATE live_meetings SET visibility=?,updated_at=? WHERE id=?', ('private', H.now(), live))
        live_meetings.ring_after_commit(c, live)


# Widest first: a meeting may move right along this once something was sent for it, never left.
WIDTH = {'team': 2, 'participants': 1, 'private': 0}


def sent_task(c, rid, meta):
    """The task its transcript was already copied into, if any."""
    row = c.execute(
        'SELECT task_id FROM meeting_deliveries WHERE meeting_id=? AND task_id IS NOT NULL', (rid,)
    ).fetchone()
    return (row and row[0]) or (meta.get('sent') or {}).get('task')


def set_audience(c, who, rid, record, meta, audience):
    if audience == 'private':
        meta.update(private=True)
        meta.pop('audience', None)
        meta.pop('audience_emails', None)
        restrict_source(c, who, rid)
    elif audience == 'team':
        meta.update(private=False)
        meta.pop('audience', None)
        meta.pop('audience_emails', None)
    elif audience == 'participants':
        meta.update(private=True, audience='participants', audience_emails=participants_of(c, rid, record))
        restrict_source(c, who, rid)


class ReviewMany(M.Contract):
    action: Literal['approve_all', 'dismiss_all']
    ids: list[str] | None = None


class ReviewSettings(M.Contract):
    auto_share: StrictBool | None = None
    review_default: Literal['review', 'auto'] | None = None


def _validate(c, who, rid, action):
    human_only(who)
    record = media.authorized(c, who, rid)
    if not meetings.filed_for(record, who):
        raise Problem('forbidden', 'Only the person this meeting is filed for may review it', 403)
    meta = record['metadata']
    target = {'approve': 'live', 'dismiss': 'dismissed', 'restore': 'pending'}[action]
    if meta['review_state'] == target:
        return record
    if action == 'approve' and meta['review_state'] != 'pending':
        raise Problem('review', 'Restore this meeting to Pending before sharing it', 409)
    if action == 'restore' and meta['review_state'] != 'dismissed':
        raise Problem('review', 'Only a dismissed meeting can be restored', 409)
    if action == 'dismiss' and meta['review_state'] != 'pending':
        raise Problem('review', 'Only a pending meeting can be dismissed', 409)
    return record


def _apply(c, auth, who, rid, action, private=None, send_to=None, audience=None):
    record = _validate(c, who, rid, action)
    meta = record['metadata']
    if action == 'approve' and send_to and meta['review_state'] == 'pending':
        meta['review_send_to'] = send_to
    target = {'approve': 'live', 'dismiss': 'dismissed', 'restore': 'pending'}[action]
    if meta['review_state'] == target:
        # Approving again with another audience (a client retrying a Save) re-files it for that audience.
        current = media.effective_audience(meta)
        # Without an audience, private:false means the Team; private:true only narrows a
        # Team meeting, so it never undoes Participants only.
        wanted = audience or ('team' if private is False else 'private' if private and current == 'team' else None)
        if action == 'approve' and wanted and wanted != current:
            # The transcript already went into a task for the wider audience; narrowing here can't recall it.
            task = sent_task(c, rid, meta)
            if task and WIDTH[wanted] < WIDTH[current]:
                raise Problem(
                    'already_sent',
                    f'Already sent to #{task} for the {"team" if current == "team" else "participants"}. '
                    'Change who can see it there.',
                    409,
                )
            audience = wanted
            set_audience(c, who, rid, record, meta, audience)
            media.save(c, meta, readable=record['transcript_readable'])
            c.execute('UPDATE media_control SET version=version+1 WHERE meeting_id=?', (rid,))
            H.event(c, who.actor, 'meeting.reviewed', rid, {'action': action, 'audience': audience})
        return media.view(c, who, rid, auth=auth)

    meta['review_state'] = target
    if action == 'approve':
        meta['reviewed_at'] = H.now()
    if action == 'approve' and private is not None:
        meta['private'] = private
        if private is False and audience is None:
            audience = 'team'
    if action == 'approve':
        # Blocker 11: when approving without an explicit override, preserve a private live meeting's
        # `participants` audience (refreshing `audience_emails` with humans + guests) instead of widening!
        if audience is None and private is not False and media.effective_audience(meta) == 'participants':
            audience = 'participants'
        set_audience(c, who, rid, record, meta, audience)
    media.save(c, meta, readable=record['transcript_readable'])
    c.execute('UPDATE media_control SET version=version+1 WHERE meeting_id=?', (rid,))
    if action == 'approve':
        meetings.announce(c, auth, rid, meta)
        destination = meta.pop('review_send_to', None)
        if destination:
            media.save(c, meta, readable=record['transcript_readable'])
            media.deliver(c, auth, who, rid, media.Send(bot_id=destination), [])
    H.event(c, who.actor, 'meeting.reviewed', rid, {'action': action})
    return media.view(c, who, rid, auth=auth)


router = api_routing.router()


@router.get(
    '/api/v2/meetings/settings',
    **api_v2(
        "Meetings",
        "getMeetingReviewSettings",
        "Your meeting review preference and Team default",
        MeetingReviewPreferences,
    ),
)
def settings(request: Request, deps: Injected):
    store = deps.store
    who = request.state.identity
    human_only(who)
    with store.read() as c:
        return meetings.review_settings(c, who)


@router.post(
    '/api/v2/meetings/settings',
    **api_v2(
        "Meetings",
        "setMeetingReviewSettings",
        "Set auto-share; only the owner sets the Team default",
        MeetingReviewPreferences,
    ),
)
def set_settings(request: Request, body: ReviewSettings, deps: Injected):
    mutate = deps.mutate
    who = request.state.identity
    human_only(who)
    if 'review_default' in body.model_fields_set and who.role != 'owner':
        raise Problem('forbidden', 'Only the Team owner may set the meeting review default', 403)

    def work(c):
        if 'auto_share' in body.model_fields_set:
            if body.auto_share is None:
                c.execute("DELETE FROM preferences WHERE actor=? AND key='meetings.auto_share'", (who.actor,))
            else:
                c.execute(
                    'INSERT INTO preferences(actor,key,value,updated_at) VALUES(?,?,?,?) '
                    'ON CONFLICT(actor,key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at',
                    (who.actor, 'meetings.auto_share', encode(body.auto_share), H.now()),
                )
        if body.review_default is not None:
            c.execute(
                'INSERT INTO registry_metadata(key,value) VALUES(?,?) '
                'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                ('meetings.review_default', encode(body.review_default)),
            )
        return meetings.review_settings(c, who)

    return mutate(request, body, work)


@router.get(
    '/api/v2/meetings',
    **api_v2(
        "Meetings",
        "listMeetings",
        "Meetings; review=pending reads your own queue, review=shared the meetings others shared with you",
        MeetingReviewList,
        parameters={
            "review": "live (default): every shared meeting you may read; pending or dismissed: your own queue; "
            "shared: the shared meetings someone else filed that are shared with you (the Team, its participants "
            "or its attendees), never one you read only as the owner",
        },
    ),
)
def listing(
    request: Request, deps: Injected, review: Literal['pending', 'live', 'dismissed', 'shared'] = 'live', q: str = ''
):
    store = deps.store
    auth = deps.auth
    who = request.state.identity
    human_only(who)
    with store.read() as c:
        rows = []
        if review == 'shared':
            found = c.execute(
                "SELECT id FROM meetings WHERE review_state='live' AND owner<>? COLLATE NOCASE "
                'ORDER BY created_at DESC',
                (who.email or '',),
            )
        else:
            found = c.execute(
                'SELECT id FROM meetings WHERE review_state=? '
                'AND (?=\'live\' OR owner=? COLLATE NOCASE) ORDER BY created_at DESC',
                (review, review, who.email),
            )
        for row in found:
            try:
                item = media.view(c, who, row[0], auth=auth)
            except Problem as exc:
                if exc.status not in (403, 404):
                    raise
                continue
            # Shared with this reader by its filer, not readable through the owner's own right to every source.
            if review == 'shared' and not media.shared_meeting({'review_state': 'live', 'metadata': item}, who):
                continue
            if not q or q.casefold() in encode(item).casefold():
                rows.append(item)
        return {'meetings': rows, 'count': len(rows), 'pending_count': meetings.pending_count(c, who)}


@router.post(
    '/api/v2/meetings/review',
    **api_v2("Meetings", "reviewMeetings", "Share or dismiss your Pending meetings", MeetingReviewList),
)
def review_many(request: Request, body: ReviewMany, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    who = request.state.identity
    human_only(who)

    def work(c):
        ids = (
            list(dict.fromkeys(body.ids))
            if body.ids is not None
            else [
                row[0]
                for row in c.execute(
                    "SELECT m.id FROM meetings m LEFT JOIN media_control mc ON mc.meeting_id=m.id "
                    "WHERE m.review_state='pending' AND lower(m.owner)=? AND mc.deleted_at IS NULL ORDER BY m.created_at,m.id",
                    (who.email.lower(),),
                )
            ]
        )
        # Validate the whole selection before publishing any of it.
        action = 'approve' if body.action == 'approve_all' else 'dismiss'
        for rid in ids:
            _validate(c, who, rid, action)
        rows = [_apply(c, auth, who, rid, action) for rid in ids]
        return {'meetings': rows, 'count': len(rows), 'pending_count': meetings.pending_count(c, who)}

    return mutate(request, body, work)


@router.post(
    '/api/v2/meetings/{id}/review',
    **api_v2("Meetings", "reviewMeeting", "Approve, dismiss or restore your own meeting", ReviewedMeeting),
)
def review_one(request: Request, id: str, body: Review, deps: Injected):
    auth = deps.auth
    mutate = deps.mutate
    return mutate(
        request,
        body,
        lambda c: _apply(c, auth, request.state.identity, id, body.action, body.private, body.send_to, body.audience),
    )


@router.get(
    '/api/v2/meetings/{id}',
    **api_v2("Meetings", "getMeeting", "Read a meeting with its notes and transcripts", ReviewedMeeting),
)
def detail(request: Request, id: str, deps: Injected):
    store = deps.store
    auth = deps.auth
    with store.read() as c:
        return media.view(c, request.state.identity, id, include_transcripts=True, auth=auth)
