"""Scratch: a task with 40 runs and 80 comments."""

import json

from backend.store import H
from backend.tests.helpers.api import runner

N = 40


def seed(api):
    store = api.app.state.store
    machine = runner(api)
    with store.transaction() as c:
        bots = [r[0] for r in c.execute("SELECT id FROM bots")][:5]
        hidden = H.task_create(c, "human:cara", "Private plan", "Secret", "human:cara", private=True, lint=False)
        secret = H.task_comment(c, "human:cara", hidden["id"], "Secret input", wake=False)
        top = H.task_create(c, "human:ana", "Top", "x", "human:ana", lint=False)
        t = H.task_create(c, "human:ana", "Release", "Checklist", "bot:" + bots[0], parent_id=top["id"], lint=False)
        tid = t["id"]
        now = H.now()
        for k in range(6):
            H.task_create(
                c, "human:ana", f"Step {k}", "Do", "human:ben" if k % 2 else "bot:ops", parent_id=tid, lint=False
            )
        for p in range(6):
            c.execute(
                "INSERT INTO bot_files(id,bot_id,task_id,scope,identity,title,kind,mime,locator,first_activity_at,last_activity_at) "
                "VALUES(?,?,?,?,?,?,'page','text/html','p.html',?,?)",
                (f"file-{p:024x}", bots[0], tid, "task:" + tid, f"page:{p}", f"Page {p}", now, now),
            )
            c.execute("INSERT INTO pages(file_id,created_at,updated_at) VALUES(?,?,?)", (f"file-{p:024x}", now, now))
        others = [hidden["id"]] + [
            H.task_create(c, "human:ana", f"Other {k}", "x", "human:ben", lint=False)["id"] for k in range(9)
        ]
        for n in range(N):
            b = bots[n % len(bots)]
            person = ("human:ana", "human:ben", "human:cara")[n % 3]
            asked = (
                secret
                if n == 1
                else H.task_comment(c, person, tid, f"Please do {n} see /api/v2/files/file-{n % 6:024x}", wake=False)
            )
            aid = f"run-{n}"
            at = H.shift(now, minutes=n * 3 - 3 * N - 5)
            end = H.shift(at, minutes=2)
            c.execute(
                "INSERT INTO jobs(id,message_id,bot_id,state,created_at,attempt_id) VALUES(?,?,?,'completed',?,?)",
                ("job-" + aid, asked["id"], b, at, aid),
            )
            c.execute(
                "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,started_at,finished_at,settled_at) VALUES(?,?,?,?,0,?,'completed',?,?,?,?,?)",
                (aid, "job-" + aid, b, machine["runner_id"], aid, at, at, at, end, end),
            )
            c.execute("UPDATE attempts SET trigger='task',task_id=?,exit='ok' WHERE id=?", (tid, aid))
            for s in range(4):
                c.execute(
                    "INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES(?,?,?,?,?)",
                    (aid, s, "tool", json.dumps({"id": f"tc{n}-{s}", "name": "Bash", "status": "done"}), at),
                )
            H.task_comment(
                c,
                "bot:" + b,
                tid,
                f"Did {n}, wrote /api/v2/files/file-{n % 6:024x}",
                wake=False,
                in_reply_to=asked["id"] if n != 1 else None,
                extra_refs={"turn_id": aid},
            )
            H._task_event(c, tid, "bot:" + b, "note", None, f"note {n}", "")
            mid = H.shift(at, minutes=1)
            other = others[n % len(others)]
            sent = H.task_comment(c, "human:cara", other, f"Elsewhere {n}", wake=False, extra_refs={"turn_id": aid})
            c.execute(
                "UPDATE messages SET created_at=?,sender_id=?,recipient_id='human:ben' WHERE id=?",
                (mid, "bot:" + b, sent["id"]),
            )
            if n % 4 == 0:
                made = H.task_create(c, "bot:" + b, f"Filed {n}", "x", "human:ben", lint=False)
                c.execute("UPDATE tasks SET created_at=? WHERE id=?", (mid, made["id"]))
                c.execute(
                    "INSERT INTO task_links(id,task_id,kind,url,title,added_by,created_at) VALUES(?,?,'link',?,?,?,?)",
                    (f"ln{n}", other, f"https://acme.example/{n}", f"L{n}", "bot:" + b, mid),
                )
        # one run going on the task's own room
        go = H.task_comment(c, "human:ana", tid, "Go on", wake=False)
        lease = H.shift(now, minutes=30)
        c.execute(
            "INSERT INTO jobs(id,message_id,bot_id,state,created_at,attempt_id) VALUES('job-live',?,?,'running',?,'run-live')",
            (go["id"], bots[0], now),
        )
        c.execute(
            "INSERT INTO attempts(id,job_id,bot_id,runner_id,generation,token_hash,state,lease_until,created_at,started_at,trigger,task_id) VALUES('run-live','job-live',?,?,1,'live','running',?,?,?,'task',?)",
            (bots[0], machine["runner_id"], lease, now, now, tid),
        )
        for s in range(60):
            c.execute(
                "INSERT INTO attempt_events(attempt_id,seq,kind,payload,created_at) VALUES('run-live',?,?,?,?)",
                (
                    s,
                    "tool" if s % 2 else "text",
                    json.dumps({"id": f"l{s}", "name": "Bash", "status": "done", "text": f"word {s}"}),
                    now,
                ),
            )
    return tid
