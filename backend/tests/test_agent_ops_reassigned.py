"""A person's task reaches Agent Ops with their rights only when they gave it to Agent Ops themselves. A bot that reassigns a
person's task to Agent Ops lends only its own rights: what they refuse goes to the person as a Confirm card."""

from backend.tests.helpers.agent_ops_confirm_cards import confirm
from backend.tests.helpers.api import assign, claim, get, headers, post, ready  # noqa: F401  (fixture)
from backend.tests.helpers.member_bots import agent_ops, finish  # noqa: F401  (fixture)
from backend.store import H


def _reassign(api, task_id, token):
    version = get(api, f"tasks/{task_id}", "ana-test")["task"]["version"]
    post(api, f"tasks/{task_id}/owner", {"owner": "botops", "version": version}, token=token)


def _started(api, machine, attempt):
    """The run has started: its work (here, a reassign) comes after, as a real run's does."""
    post(api, f"attempts/{attempt['id']}/started", {"thread_id": "t"}, machine["token"])
    return attempt


def _complete(api, machine, attempt):
    post(api, f"attempts/{attempt['id']}/complete", {"outcome": "completed", "last_seq": 0}, machine["token"])


def _write_everywhere(api, token):
    return api.put("/api/v2/bots/ops/repositories", json={"mode": "all", "all_access": "write"}, headers=headers(token))


def test_a_bot_reassigning_a_persons_task_to_agent_ops_lends_only_its_own_rights(api, agent_ops):
    assign(api, agent_ops, "ops")
    ready(api, agent_ops, ["botops", "ops"])
    task = post(api, "tasks", {"owner": "ops", "title": "Write the release notes", "body": "For 0.4"}, token="ana-test")
    ops = _started(api, agent_ops, claim(api, agent_ops, "ops"))
    _reassign(api, task["id"], ops["token"])
    _complete(api, agent_ops, ops)
    attempt = claim(api, agent_ops, "botops")
    before = get(api, "bots/ops/repositories", "ana-test")
    tried = _write_everywhere(api, attempt["token"])
    assert tried.status_code == 200, tried.text
    assert tried.json()["needs_confirm"] is True
    assert get(api, "bots/ops/repositories", "ana-test") == before
    with api.app.state.store.read() as c:
        assert H.task(c, task["id"])["requester_id"] == "human:ana"
        card = c.execute("SELECT owner FROM assistant_actions WHERE id=?", (tried.json()["action"]["id"],)).fetchone()
        assert card["owner"] == "human:ana"
    # Citing the task as a follow-through lends nothing either.
    cited = api.put(
        "/api/v2/bots/ops/repositories",
        headers=headers(attempt["token"]),
        json={"mode": "all", "all_access": "write", "on_behalf_of": task["id"]},
    )
    assert cited.status_code == 403, cited.text
    assert get(api, "bots/ops/repositories", "ana-test") == before


def test_a_person_who_gives_their_own_task_to_agent_ops_lends_their_rights(api, agent_ops):
    assign(api, agent_ops, "ops")
    ready(api, agent_ops, ["botops", "ops"])
    task = post(api, "tasks", {"owner": "ops", "title": "Give Ops write access", "body": "x"}, token="ana-test")
    _reassign(api, task["id"], "ana-test")
    attempt = claim(api, agent_ops, "botops")
    tried = _write_everywhere(api, attempt["token"])
    assert tried.status_code == 200, tried.text
    assert "needs_confirm" not in tried.json()
    assert get(api, "bots/ops/repositories", "ana-test")["all_access"] == "write"


def test_agent_ops_moving_a_persons_task_to_itself_with_lent_rights_lends_nothing_later(api, agent_ops):
    """Agent Ops acts with Ana's rights on one request and reassigns another of her tasks to itself. That reassignment is
    Agent Ops', not Ana's: the moved task's own run never acts as her."""
    assign(api, agent_ops, "ops")
    ready(api, agent_ops, ["botops", "ops"])
    other = post(api, "tasks", {"owner": "ops", "title": "Tidy the backlog", "body": "x"}, token="ana-test")
    post(api, "tasks", {"owner": "botops", "title": "Rename the Ops bot", "body": "x"}, token="ana-test")
    first = _started(api, agent_ops, claim(api, agent_ops, "botops"))
    _reassign(api, other["id"], first["token"])
    with api.app.state.store.read() as c:
        moved = c.execute(
            "SELECT actor_id AS actor FROM history_events WHERE subject_type='task' AND subject_id=? AND kind='reassign' ORDER BY created_at DESC LIMIT 1",
            (other["id"],),
        ).fetchone()
        assert moved["actor"] == "human:ana"  # made with her rights, through Agent Ops
    _complete(api, agent_ops, first)
    later = claim(api, agent_ops, "botops")
    with api.app.state.store.read() as c:
        started = c.execute(
            "SELECT j.message_id FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.id=?",
            (later.get("attempt_id") or later["id"],),
        ).fetchone()
        assert H.message_task_id(H.message(c, started["message_id"])) == other["id"]
    before = get(api, "bots/ops/repositories", "ana-test")
    tried = _write_everywhere(api, later["token"])
    assert tried.status_code == 403, tried.text
    assert get(api, "bots/ops/repositories", "ana-test") == before


def test_a_later_wake_run_citing_a_task_a_bot_moved_to_agent_ops_lends_nothing(api, agent_ops):
    """A Tico wake (the daily update) starts a run with no requester; citing the task Ops moved must not lend Ana's
    rights as a follow-through on her request would."""
    assign(api, agent_ops, "ops")
    ready(api, agent_ops, ["botops", "ops"])
    task = post(api, "tasks", {"owner": "ops", "title": "Write the release notes", "body": "For 0.4"}, token="ana-test")
    ops = _started(api, agent_ops, claim(api, agent_ops, "ops"))
    _reassign(api, task["id"], ops["token"])
    _complete(api, agent_ops, ops)
    finish(api, agent_ops, claim(api, agent_ops, "botops"))  # the moved task's own notice
    with api.app.state.store.transaction() as c:
        H.say(c, H.TICO_ACTOR, "bot:botops", "Time for your daily update.", kind="notice", refs={"wake": "update"})
    later = claim(api, agent_ops, "botops")
    before = get(api, "bots/ops/repositories", "ana-test")
    cited = api.put(
        "/api/v2/bots/ops/repositories",
        json={"mode": "all", "all_access": "write"},
        headers={**headers(later["token"]), "X-Tico-On-Behalf-Of": task["id"]},
    )
    assert cited.status_code == 403, cited.text
    assert "gave it to Agent Ops" in cited.json()["error"]["detail"]
    assert get(api, "bots/ops/repositories", "ana-test") == before


def test_the_persons_comment_on_a_task_a_bot_moved_requires_repo_grant_confirmation(api, agent_ops):
    assign(api, agent_ops, "ops")
    ready(api, agent_ops, ["botops", "ops"])
    task = post(api, "tasks", {"owner": "ops", "title": "Write the release notes", "body": "For 0.4"}, token="ana-test")
    ops = _started(api, agent_ops, claim(api, agent_ops, "ops"))
    _reassign(api, task["id"], ops["token"])
    _complete(api, agent_ops, ops)
    finish(api, agent_ops, claim(api, agent_ops, "botops"))  # the moved task's own notice
    post(
        api,
        f"tasks/{task['id']}/comments",
        {"text": "Go ahead and give Ops write everywhere", "to": "bot:botops"},
        token="ana-test",
    )
    later = claim(api, agent_ops, "botops")
    before = get(api, "bots/ops/repositories", "ana-test")
    tried = _write_everywhere(api, later["token"])
    assert tried.status_code == 200, tried.text
    card = tried.json()
    assert card["needs_confirm"] is True and card["action"]["status"] == "pending"
    assert get(api, "bots/ops/repositories", "ana-test") == before
    with api.app.state.store.read() as c:
        stored = c.execute(
            "SELECT owner, conversation_id FROM assistant_actions WHERE id=?", (card["action"]["id"],)
        ).fetchone()
        assert (stored["owner"], stored["conversation_id"]) == (
            "human:ana",
            H.task(c, task["id"])["conversation_id"],
        )
    confirmed = confirm(api, card, "ana-test")
    assert confirmed["action"]["status"] == "done"
    granted = get(api, "bots/ops/repositories", "ana-test")
    assert (granted["mode"], granted["all_access"]) == ("all", "write")
