"""tico health check / GET /api/v2/health/issues: spend checks share one company Default."""

from backend import fleet_check, usage_limits


def test_pause_reason_batch_and_single_read_pick_the_same_newest_row_on_a_tied_time(api):
    """Two pauses with the same `since`: the batch and the single-row read both take the one inserted last."""
    from backend.fleet_check import PAUSE_REASON_SQL, prime_pause_reasons
    from backend.read_cache import one

    store = api.app.state.store
    with store.transaction() as c:
        for row_id, reason in (("older", "over limit"), ("newer", "manual")):
            c.execute(
                "INSERT INTO bot_status_history(id,bot,state,focus,task_id,started_at,ended_at,reason,by) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (row_id, "tied", "paused", "", "", "2026-11-01T10:00:00Z", None, reason, "t"),
            )
    with store.read_transaction() as c:
        prime_pause_reasons(c, ["tied"])
        batched = one(c, PAUSE_REASON_SQL, ("tied",))["reason"]
        single = c.execute(PAUSE_REASON_SQL, ("tied",)).fetchone()["reason"]
    assert batched == single == "manual"


def test_a_bot_list_works_out_what_its_bots_share_once(api, monkeypatch):
    """The fleet check lists every bot's tools: their computer's report, the team roster and the shared repositories
    are read once for all of them, and each bot's list is what it is when asked alone."""
    from backend import bot_tools, repositories, routines, store as S
    from backend.tests.helpers.run_failures import setup
    from backend.tests.helpers.status_reads import busy

    machine = setup(api, monkeypatch, tasks=1)
    busy(api, machine, 1, 4)
    store = api.app.state.store
    settings = store.settings
    bots = [f"busy-{n}" for n in range(1, 5)]
    alone = []
    for bot in bots:
        with store.read_transaction() as c:
            alone.append(bot_tools.listing(c, settings, bot))
    done = {"report": 0, "roster": 0, "repositories": 0}

    def counted(name, real):
        def call(*args):
            done[name] += 1
            return real(*args)

        return call

    parse = counted("report", S.readiness_document)
    monkeypatch.setattr(S, "readiness_document", parse)
    monkeypatch.setattr(bot_tools, "readiness_document", parse, raising=False)
    monkeypatch.setattr(routines, "_roster", counted("roster", routines._roster))
    monkeypatch.setattr(repositories.Reads, "all_mode", counted("repositories", repositories.Reads.all_mode))
    with store.read_transaction() as c:
        bot_tools.prime_state(c, bots)
        reads = repositories.Reads(c, bots)
        assert [bot_tools.listing(c, settings, bot, reads=reads) for bot in bots] == alone
    assert done["report"] == 1 and done["roster"] <= 1 and done["repositories"] == 1
