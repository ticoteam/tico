"""What the web journeys (web/e2e/journeys.ts) start from, on the Acme world that seeded.py runs. All of it is made up.

- Dana's inbox, dana@acme.example, on her own Connect Google grant (the `connected_inbox` seed) and read from a fake
  Gmail (backend/tests/helpers/fake_gmail.py): three letters in it, and the Engineering Lead may write from it.
- An email the Engineering Lead wrote and is holding for Dana's OK (email_sending.enqueue under the company's "ask
  first" policy): its case is in her Needs you, and its card in the lead's chat with her. A second one from the Release
  Manager waits too, so an answer in Needs you has a next case to go on to.
- A Launch pipeline (Plan, Build, Ship) with two tasks in Plan, for the board.
- Anthropic and OpenAI on as the company's providers, as onboarding leaves them, so Settings > Models has models.
- A thread Dana opened with Omar.

seed() returns the ids a journey needs. It also adds test routes on the server: POST /_e2e/drain (one pass of the
email queue, as the server's own sender runs it), GET /_e2e/sent (what reached the fake Gmail) and POST /_e2e/made (a task on which the Engineering Lead
made a video, two pictures and a page; only the journey that looks at them calls it) and POST /_e2e/turn (an agent's
next run, as the fake runner runs it: `step=start` claims and starts it and writes the first words of its reply,
`step=done` completes it with the whole reply, or with none when `text` is empty), POST /_e2e/listening (a
watch of Dana's that gathered `count` matches; only the Matches journey calls it) and POST /_e2e/many (a run of
Dana's tasks in one pipeline, for the journey on long lists).
"""

import base64
import io
import sqlite3
import uuid
from email.message import EmailMessage

from fastapi.responses import JSONResponse

from evals.redesign.harness import CLAUDE_ID, DANA, DANA_ID, LEAD, LEAD_ID, RELEASE_ID
from evals.redesign.seeds import SEEDS

BOX = "dana@acme.example"
VENDOR = "orders@northwind.example"
SUBJECT = "Order 1042 is on its way"
BILLING = "billing@cloud.example"
SUBJECT_2 = "November invoice paid"


def _ok(reply, what):
    if not 200 <= reply.status < 300:
        raise RuntimeError(f"{what}: {reply.status} {reply.excerpt()}")
    return reply.body


def _mime(to, subject, body):
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = BOX, to, subject
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


def _route(world, path, fn, methods):
    world.app.router.add_api_route(path, fn, methods=methods)
    world.app.router.routes.insert(0, world.app.router.routes.pop())


def mail(world):
    """The fake Gmail behind Dana's inbox, her letters, the lead's write access and a held email from the lead."""
    from backend import gmail_live, gmail_watch, google_tokens, hubdb
    from backend.modules.channels.mail import email_sending as S, mailbox_access as MA
    from backend.auth import Identity
    from backend.tests.helpers.fake_gmail import FakeGmail, forget_caches

    SEEDS["connected_inbox"](world)
    fake = FakeGmail()
    world.patch(gmail_live, "gmail_call", lambda _real: fake)
    world.patch(gmail_live, "gmail_delete_call", lambda _real: fake.delete)
    world.patch(gmail_live, "send_call", lambda _real: fake.send)
    world.patch(google_tokens, "token", lambda _real: lambda c, mailbox, service, write=False: "fake-gmail-token")
    world.patch(gmail_watch, "watched", lambda _real: lambda c, mailbox: True)
    forget_caches()
    letters = [
        ("m-1", "t-1", VENDOR, "Order 1042 shipped", "Your order left the warehouse this morning."),
        ("m-2", "t-2", "hello@studio.example", "Draft logo, round two", "Three options attached for Friday."),
        ("m-3", "t-3", "billing@cloud.example", "Your November invoice", "Your invoice is ready to download."),
    ]
    for i, (mid, thread, sender, subject, body) in enumerate(letters):
        fake.add(
            BOX,
            mid,
            thread=thread,
            sender=sender,
            to=[BOX],
            subject=subject,
            body=body,
            epoch=1_792_483_200 - i * 3600,  # Oct 20, 2026, the world's day: 08:00 UTC, then an hour apart
            message_id=f"<{mid}@mail.example>",
        )
    owner = Identity("human:" + DANA_ID, "owner", email=BOX)
    with world.store.transaction() as c:
        row = MA.ensure_mailbox(c, BOX, person_id=DANA_ID, created_by="human:" + DANA_ID)
        MA.grant(c, "human:" + DANA_ID, row["id"], "bot", LEAD_ID, "read_write")
        MA.grant(c, "human:" + DANA_ID, row["id"], "bot", RELEASE_ID, "read_write")
        # no undo window and no pacing, so one pass of the queue sends an approved email
        S.update_policy(c, owner, "company", S.PolicyUpdate(undo_seconds=0, pacing_seconds=0))
        held = S.enqueue(
            c,
            world.app.state.auth,
            "bot:" + LEAD_ID,
            S.Enqueue(
                mailbox=BOX,
                raw=_mime(VENDOR, SUBJECT, "Hi, order 1042 left our warehouse today. Tracking follows.\n\nDana"),
            ),
            {"legal_or_money": False, "status": "classified"},
        )
        later = S.enqueue(
            c,
            world.app.state.auth,
            "bot:" + RELEASE_ID,
            S.Enqueue(mailbox=BOX, raw=_mime(BILLING, SUBJECT_2, "Hi, the November invoice is paid.\n\nDana")),
            {"legal_or_money": False, "status": "classified"},
        )
    for what, row in (("the lead's", held), ("the release manager's", later)):
        if row["state"] != "waiting_approval":
            raise RuntimeError(f"{what} email is not held for an OK: {row['state']}")

    with world.store.read() as c:
        first_number = hubdb.task(c, held["approval_task_id"])["number"]
        next_number = hubdb.task(c, later["approval_task_id"])["number"]

    store, auth = world.store, world.app.state.auth

    def drain():
        S.drain(store, auth)  # reconcile: an OK makes the email due
        S.drain(store, auth)  # and the next pass sends it
        return JSONResponse({"sent": len(fake.sent)})

    def sent():
        return JSONResponse([{"mailbox": box, "mime": mime.decode(errors="replace")} for box, mime, _ in fake.sent])

    _route(world, "/_e2e/drain", drain, ["POST"])
    _route(world, "/_e2e/sent", sent, ["GET"])
    return {
        "send": held["id"],
        "approval": held["approval_id"],
        "subject": SUBJECT,
        "number": first_number,
        "mailbox": BOX,
        "next": {"send": later["id"], "approval": later["approval_id"], "subject": SUBJECT_2, "number": next_number},
    }


def board(world):
    """The Launch pipeline, its three stages, and two of Dana's tasks in Plan."""
    _ok(
        world.api(
            "post",
            "/api/v2/pipelines/launch",
            {
                "name": "Launch",
                "prefix": "LA",
                "goal": "Launch notes go out.",
                "stages": [{"name": n, "owner": "assignee"} for n in ("Plan", "Build", "Ship")],
            },
            who=DANA,
        ),
        "the Launch pipeline",
    )
    made = []
    for title in ("Draft the launch note", "Pick the launch date"):
        task = _ok(
            world.api("post", "/api/v2/tasks", {"title": title, "owner": DANA_ID, "pipeline": "launch"}, who=DANA),
            title,
        )
        task = task.get("task", task)
        made.append({"id": task["id"], "number": task["number"], "title": title})
    if not all(t["number"] for t in made):
        raise RuntimeError(f"the Launch tasks have no numbers: {made}")
    return {"pipeline": "launch", "tasks": made}


# A video's first bytes (an MP4 box), so the upload is taken as one; the journey looks at its poster, never plays it.
CLIP = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + bytes(2048)


def _frame(sky, sea, sun, label):
    """A made-up picture, 640x400: sky over sea, a sun, a caption. PNG bytes."""
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (640, 400), sky)
    draw = ImageDraw.Draw(im)
    draw.rectangle((0, 250, 640, 400), fill=sea)
    draw.ellipse((420, 70, 540, 190), fill=sun)
    draw.rectangle((0, 330, 640, 400), fill=(236, 214, 170))
    draw.text((24, 24), label, fill=(255, 255, 255))
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def made(world):
    """POST /_e2e/made?title=...: a Launch task the Engineering Lead owns, on which it made two pictures, then a video
    (with its poster), then a page."""

    def attach(task, name, data, mime, poster=None):
        files = {"file": (name, data, mime), **({"poster": ("poster.png", poster, "image/png")} if poster else {})}
        headers = {"Authorization": "Bearer " + LEAD, "Idempotency-Key": str(uuid.uuid4())}
        reply = world.client.post(f"/api/v2/tasks/{task}/files", headers=headers, files=files)
        if reply.status_code >= 300:
            raise RuntimeError(f"{name}: {reply.status_code} {reply.text[:300]}")
        return reply.json()["file_id"]

    def make(title: str):
        body = {"title": title, "owner": LEAD_ID, "pipeline": "launch"}
        task = _ok(world.api("post", "/api/v2/tasks", body, who=DANA), title)
        task = task.get("task", task)
        attach(
            task["id"], "beach-wide.png", _frame((120, 180, 230), (40, 110, 170), (255, 210, 90), "Wide"), "image/png"
        )
        attach(
            task["id"], "beach-close.png", _frame((240, 150, 110), (60, 90, 150), (255, 240, 200), "Close"), "image/png"
        )
        poster = _frame((30, 40, 80), (20, 60, 110), (250, 250, 230), "Night cut")
        video = attach(task["id"], "beach-cut.mp4", CLIP, "video/mp4", poster=poster)
        page = {
            "name": "promo-plan.html",
            "title": "Promo plan",
            "text": "<!doctype html><html><head><title>Promo plan</title></head><body><h1>Promo plan</h1>"
            "<p>Post the cut on Friday; the two stills go with it.</p></body></html>",
            "task": task["id"],
        }
        _ok(world.api("post", "/api/v2/pages", page, who=LEAD), "the page")
        return JSONResponse({"id": task["id"], "number": task["number"], "title": title, "video": video})

    _route(world, "/_e2e/made", make, ["POST"])


USAGE = {
    "input_tokens": 1000,
    "cached_tokens": 0,
    "output_tokens": 100,
    "model": "claude-opus-5-5",
    "runtime": "claude",
    "billing": "api",
}


def turns(world):
    """POST /_e2e/turn?bot=...&step=start&text=...: the bot's next run starts on the world's runner and writes `text`,
    the first words of its reply; it answers the run's id. POST /_e2e/turn?attempt=...&step=done&text=...: that run
    completes with `text`, its whole reply, or with no reply when `text` is empty."""
    runner = world.runner["token"]
    sent = {}  # each run's last event seq, which its completion names

    def turn(step: str, text: str, bot: str = "", attempt: str = ""):
        if step == "start":
            world.scheduler_pass()
            claim = _ok(
                world.api("post", "/api/v2/jobs/claim", {"bot": bot, "start_places": True}, who=runner), "claim"
            )
            if not (claim or {}).get("attempt"):
                raise RuntimeError(f"no run of {bot} to claim: {claim}")
            attempt = claim["attempt"]["id"]
            base = f"/api/v2/attempts/{attempt}"
            _ok(world.api("post", f"{base}/started", {"thread_id": "e2e"}, who=runner), "start")
            sent[attempt] = 1 if text else 0
            if text:
                words = {"events": [{"seq": 1, "kind": "delta", "payload": {"text": text}}]}
                _ok(world.api("post", f"{base}/events", words, who=runner), "words")
        else:
            done = {"outcome": "completed", "last_seq": sent.get(attempt, 1), "limited": False, "usage": USAGE}
            done.update({"text": text} if text else {})
            _ok(world.api("post", f"/api/v2/attempts/{attempt}/complete", done, who=runner), "complete")
        return JSONResponse({"attempt": attempt})

    _route(world, "/_e2e/turn", turn, ["POST"])


def listening(world):
    """POST /_e2e/listening?count=250: a watch Dana owns (one Reddit search) that gathered `count` matches,
    saved 200 to a call as a source's reader saves them. It answers the watch's id."""

    def watch(count: int = 250):
        trigger = {
            "type": "listening",
            "sources": [{"id": "s1", "kind": "search", "site": "reddit", "target": "standup tools"}],
            "rules": [],
            "limits": [{"count": 5, "per": "day"}],
            "at": "08:00",
            "tz": "UTC",
        }
        note = {"id": "tell", "type": "action", "do": "note", "args": {"text": "{{listening.text}}"}}
        body = {"name": "Standup tools", "owner": "person:" + DANA_ID, "trigger": trigger, "steps": [note]}
        made = _ok(world.api("post", "/api/v2/automations", body, who=DANA), "the watch")
        sources = _ok(world.api("get", f"/api/v2/listening/sources?automation={made['id']}", who=DANA), "its sources")
        source = sources["sources"][0]["id"]
        posts = [
            {
                "native_id": str(n),
                "url": f"https://acme.example/post/{n}",
                "author": "@host",
                "text": f"Post {n} on standups",
            }
            for n in range(count)
        ]
        for at in range(0, count, 200):
            save = {"status": "ok", "error": "", "items": posts[at : at + 200]}
            _ok(world.api("post", f"/api/v2/listening/sources/{source}/items", save, who=DANA), "its matches")
        return JSONResponse({"id": made["id"]})

    _route(world, "/_e2e/listening", watch, ["POST"])


def many(world):
    """POST /_e2e/many?n=...&title=...&pipeline=...&label=...: `n` of Dana's tasks in that pipeline's first stage
    (General's when none is named), titled "<title> 1" to "<title> n" and tagged `label` when one is named, for the
    journey on long lists."""

    def make(n: int, title: str, pipeline: str = "", label: str = ""):
        made = []
        for i in range(1, n + 1):
            body = {"title": f"{title} {i}", "owner": DANA_ID, "labels": [label] if label else []}
            body.update({"pipeline": pipeline} if pipeline else {})
            task = _ok(world.api("post", "/api/v2/tasks", body, who=DANA), body["title"])
            made.append(task.get("task", task)["id"])
        return JSONResponse({"ids": made})

    _route(world, "/_e2e/many", make, ["POST"])


def providers(world):
    _ok(
        world.api(
            "put",
            "/api/v2/providers",
            {"enabled": ["anthropic", "openai"], "runtime": "claude", "model": "claude-opus-5-5"},
            who=DANA,
        ),
        "the providers",
    )


def thread(world):
    """Dana's thread with Omar (made on first read, as the app opens it)."""
    return _ok(world.api("get", "/api/v2/threads/dm?with=human:omar", who=DANA), "the thread with Omar")["id"]


def mail_setup(world):
    """POST /_e2e/mail-setup: Agent Ops, asked by Dana, prepares one setup of Builder Claude on her inbox (read and
    write, replies and new, known addresses, 20 a day, ending 31 Jan 2027). The product posts Dana its Confirm card
    (mail_setup.post_cards): the fixture never does, so a product that stops posting fails the journey. With
    `?policy_only=1` the setup only sets its daily cap to 10 and grants no access. `later` puts that many newer messages
    from Agent Ops under the card. With `?mandate=1` it drafts a mandate with those limits instead, posted the same way;
    with `?use=<mandate>` Agent Ops prepares the setup under that one, in a run Dana's newest message to it started.
    Only the mail setup and mandate journeys call it; it answers the setup's or the mandate's id."""
    from backend.auth import Identity
    from backend.store import H

    from backend.modules.channels.mail import mail_mandate as MM
    from backend.modules.channels.mail import mail_setup as MS

    agent_ops = Identity("human:" + DANA_ID, "owner", email=BOX, via="botops")

    def prepare(policy_only: bool = False, later: int = 0, mandate: bool = False, use: str = ""):
        from backend.store import Problem

        try:
            return _use(use) if use else _prepare(policy_only, later, mandate)
        except (RuntimeError, Problem, sqlite3.Error) as e:  # said to the journey, which prints it with its failure
            return JSONResponse({"error": repr(e)}, status_code=500)

    def _use(mandate):
        now = H.now()
        with world.store.transaction() as c:
            job = c.execute(
                "SELECT j.id FROM jobs j JOIN messages m ON m.id=j.message_id WHERE j.bot_id=? AND m.sender_id=? "
                "ORDER BY m.created_at DESC LIMIT 1",
                (H.FLEET_MAINTAINER, "human:" + DANA_ID),
            ).fetchone()["id"]
            runner = c.execute("SELECT id FROM runners LIMIT 1").fetchone()["id"]
            c.execute(
                "INSERT INTO attempts(id, job_id, bot_id, runner_id, generation, token_hash, state, lease_until, "
                "created_at) VALUES('mandate-run',?,?,?,1,'mandate-run','running',?,?)",
                (job, H.FLEET_MAINTAINER, runner, now, now),
            )
            run = Identity(
                "human:" + DANA_ID,
                "owner",
                email=BOX,
                via="botops",
                task_actor="bot:" + H.FLEET_MAINTAINER,
                attempt_id="mandate-run",
            )
            body = MS.SetupRequest(
                mailbox=BOX,
                access="read_write",
                policy={"what": "replies_and_new", "to": "known_addresses", "daily_cap": 20},
                mandate=mandate,
            )
            auth = world.app.state.auth
            made = MS.prepare(c, auth, run, CLAUDE_ID, body, post=False)
            done = MM.use(c, auth, run, mandate, made["id"], body)
        return JSONResponse({"setup": done["id"], "state": done["state"], "why": done.get("mandate_refused", "")})

    def _prepare(policy_only, later, mandate):
        with world.store.transaction() as c:
            if not c.execute("SELECT 1 FROM bots WHERE id=?", (H.FLEET_MAINTAINER,)).fetchone():
                c.execute(
                    "INSERT INTO bots(id,slug,display_name,state) VALUES(?,?,'Agent Ops','active')",
                    (H.FLEET_MAINTAINER, H.FLEET_MAINTAINER),
                )
                c.execute("INSERT INTO bot_config(bot,owner_id) VALUES(?,?)", (H.FLEET_MAINTAINER, DANA_ID))
        if mandate:
            limits = {"access": "read_write", "what": "replies_and_new", "to": "known_addresses", "daily_cap": 20}
            asked = {
                "agent": H.FLEET_MAINTAINER,
                "mailbox": BOX,
                "limits": limits,
                "expires_at": H.shift(H.now(), days=30),
            }
            with world.store.transaction() as c:
                drafted = MM.draft(c, world.app.state.auth, agent_ops, CLAUDE_ID, MM.Draft.model_validate(asked))
            return JSONResponse({"mandate": drafted["id"]})
        body = {
            "mailbox": BOX,
            "access": "read_write",
            "policy": {"what": "replies_and_new", "to": "known_addresses", "daily_cap": 20},
            "ends_at": "2027-01-31T00:00:00Z",
        }
        if policy_only:
            body = {"mailbox": BOX, "policy": {"daily_cap": 10}}
        # Agent Ops acting for Dana, as its turn's own token is (part 1's tests cover that route's way in).
        with world.store.transaction() as c:
            setup = MS.prepare(c, world.app.state.auth, agent_ops, CLAUDE_ID, MS.SetupRequest(**body))
            card = c.execute(
                "SELECT conversation_id FROM messages WHERE sender_id=? AND json_extract(refs,'$.shows[0]')=?",
                (H.TICO_ACTOR, "mail_setup:" + setup["id"]),
            ).fetchone()
            for n in range(later):
                text = f"Later note {n + 1}"
                H.say(c, "bot:" + H.FLEET_MAINTAINER, "human:" + DANA_ID, text, conversation_id=card["conversation_id"])
        return JSONResponse({"setup": setup["id"]})

    _route(world, "/_e2e/mail-setup", prepare, ["POST"])


def seed(world):
    providers(world)
    made(world)
    turns(world)
    listening(world)
    many(world)
    mail_setup(world)
    return {"mail": mail(world), "board": board(world), "thread": thread(world)}
