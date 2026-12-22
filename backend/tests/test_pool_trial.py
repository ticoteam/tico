from backend.pool_trial import decision, Window


def sample(**values):
    return Window.model_validate(
        dict(
            start_utc_seconds=0,
            duration_seconds=1800,
            work_class="qa_report",
            cap=24,
            at_cap_seconds=90,
            eligible=120,
            completed=100,
            queue_p95_seconds=50,
            infrastructure_failures=0,
            duplicate_starts=0,
            stale_commits=0,
            lost_evidence=0,
            cross_task_writes=0,
            oom_restarts=0,
            expired_leases=0,
            api_p95_ms=700,
            claim_or_renew_timeouts=0,
            sustained_db_wait_ms=95,
            sustained_resource_hold=False,
            provider_throttled=False,
            fixture_collision=False,
            cost_micros=1000,
            budget_micros=1300,
        )
        | values
    )


def test_each_trial_requires_fresh_evidence_and_stops_at_48():
    for old, cap, proposed in [(24, 24, 32), (24, 32, 40), (32, 40, 48)]:
        trial = sample(start_utc_seconds=1800, cap=cap, queue_p95_seconds=40, cost_micros=1100)
        assert decision(sample(cap=old), trial) == {"action": "next_trial", "cap": proposed}
    assert decision(sample(cap=40), sample(start_utc_seconds=1800, cap=48, completed=115))["reason"] == "target_reached"
    for problem in (
        {"eligible": 99},
        {"duration_seconds": 300},
        {"at_cap_seconds": 0},
        {"start_utc_seconds": 1200},
        {"work_class": "review"},
        {"cap": 40},
        {"queue_p95_seconds": 4},
    ):
        trial = sample(**({"start_utc_seconds": 1800, "completed": 115} | problem))
        assert decision(sample(), trial)["action"] == "hold"


def test_a_faster_queue_cannot_mask_bad_renewals_cost_or_lost_work():
    trial = sample(
        start_utc_seconds=1800,
        cap=32,
        queue_p95_seconds=32,
        api_p95_ms=10691,
        claim_or_renew_timeouts=1,
        cost_micros=1101,
        infrastructure_failures=1,
        provider_throttled=True,
    )
    assert decision(sample(), trial) == {
        "action": "rollback",
        "cap": 24,
        "reasons": ["hub", "capacity", "reliability", "cost"],
    }
    assert decision(sample(), sample(duplicate_starts=1, eligible=1))["action"] == "disable_remote"
    assert decision(sample(), sample(cap=32, eligible=1, claim_or_renew_timeouts=1))["action"] == "rollback"
    bad = sample(duplicate_starts=1)
    assert decision(bad, sample(claim_or_renew_timeouts=1))["action"] == "disable_remote"
    assert decision(bad, sample(start_utc_seconds=1800))["action"] == "hold"
