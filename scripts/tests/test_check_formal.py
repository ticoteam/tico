import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_formal  # noqa: E402

# A stand-in for everystate: it answers like everystate -json, `ok` for a .cfg and an invariant break for a
# .broken.cfg, unless LIE names the config it should answer the other way for or KEPT names the one invariant it checks.
# A conform exits CONFORM_EXIT, or CONFORM_<trace stem>__<config stem> for that run and config (- and . read as _); at exit
# 12 it names CONFORM_BREAKS (default Promise) as the invariant the run breaks.
FAKE = """#!{python}
import json, os, sys
args = sys.argv[1:]
path = args[args.index("-config") + 1]
cfg = os.path.basename(path)
if args[0] == "conform":
    trace = os.path.basename(args[args.index("-trace") + 1])[: -len(".jsonl")]
    key = ("CONFORM_" + trace + "__" + cfg[: -len(".cfg")]).replace("-", "_").replace(".", "_")
    code = int(os.environ.get(key, os.environ.get("CONFORM_EXIT", "0")))
    if code == 12:
        print(json.dumps({{"status": "invariant", "name": os.environ.get("CONFORM_BREAKS", "Promise")}}))
    sys.exit(code)
checked = [line.split()[1:] for line in open(path) if line.startswith("INVARIANTS")][0]
broken = cfg.endswith(".broken.cfg") != (os.environ.get("LIE") == cfg)
if checked[1:] == [os.environ.get("KEPT")]:
    broken = False
if broken:
    name = os.environ.get("BREAKS") or checked[-1]
    print(json.dumps({{"status": "invariant", "name": name, "trace": [{{"action": None}}, {{"action": "Hold"}}]}}))
    sys.exit(12)
print(json.dumps({{"status": "ok", "distinct": 5, "depth": 3}}))
"""

GOOD = """\\* the model with the fixes
SPECIFICATION Spec
CONSTANTS
  ApplyFixes = TRUE
INVARIANTS TypeOK Promise
CHECK_DEADLOCK FALSE
"""


def spec_dir(tmp_path, names=("Queue",)):
    formal = tmp_path / "formal"
    formal.mkdir()
    for name in names:
        (formal / f"{name}.tla").write_text(f"---- MODULE {name} ----\n====\n")
        (formal / f"{name}.cfg").write_text(GOOD)
        (formal / f"{name}.broken.cfg").write_text(
            GOOD.replace("TRUE", "FALSE").replace("with the fixes", "of main before the fix")
        )
    return formal


@pytest.fixture
def fake(tmp_path):
    exe = tmp_path / "bin" / "everystate"
    exe.parent.mkdir()
    exe.write_text(FAKE.format(python=sys.executable))
    exe.chmod(0o755)
    return [str(exe)]


@pytest.fixture(autouse=True)
def no_real_fixtures(monkeypatch):
    monkeypatch.setattr(check_formal, "FIXTURES", [])


def test_the_real_formal_folder_keeps_its_layout(monkeypatch):
    monkeypatch.undo()  # the real fixture list too
    assert check_formal.lint() == []
    assert len(list(check_formal.FORMAL.glob("*.tla"))) == 8


def test_a_broken_config_may_differ_only_in_apply_fixes(tmp_path):
    formal = spec_dir(tmp_path)
    (formal / "Queue.broken.cfg").write_text(GOOD.replace("TRUE", "FALSE").replace("TypeOK Promise", "TypeOK"))
    assert check_formal.lint(formal) == ["Queue.broken.cfg: differs from Queue.cfg in more than ApplyFixes"]


def test_invariants_listed_over_several_lines_are_refused(tmp_path):
    # promises() reads the INVARIANTS line alone, so a name on a line below it would never be checked on its own.
    formal = spec_dir(tmp_path)
    for name, flag in (("Queue.cfg", "TRUE"), ("Queue.broken.cfg", "FALSE")):
        (formal / name).write_text(GOOD.replace("TRUE", flag).replace("TypeOK Promise", "TypeOK\n  Promise"))
    assert check_formal.lint(formal) == [
        "Queue.cfg: names its invariants on the INVARIANTS line itself, not on lines below it",
        "Queue.broken.cfg: names its invariants on the INVARIANTS line itself, not on lines below it",
    ]


def test_each_spec_needs_both_configs_and_no_deadlock_check(tmp_path):
    formal = spec_dir(tmp_path, ("Queue", "Lease"))
    (formal / "Lease.broken.cfg").unlink()
    for name in ("Queue.cfg", "Queue.broken.cfg"):
        (formal / name).write_text((formal / name).read_text().replace("CHECK_DEADLOCK FALSE\n", ""))
    assert check_formal.lint(formal) == [
        "Lease: needs both Lease.cfg and Lease.broken.cfg",
        "Queue.cfg: needs CHECK_DEADLOCK FALSE (a model may stop when its work is done)",
        "Queue.broken.cfg: needs CHECK_DEADLOCK FALSE (a model may stop when its work is done)",
    ]


def test_a_fixed_model_that_passes_and_a_broken_one_that_fails_both_pass(tmp_path, fake):
    formal = spec_dir(tmp_path)
    results = check_formal.check(fake, trace=False, formal=formal)
    assert [(r.name, r.ok) for r in results] == [
        ("Queue (Queue.cfg)", True),
        ("Queue (Queue.broken.cfg, Promise alone)", True),
    ]
    assert results[1].detail == "breaks Promise as expected: Init -> Hold"


def test_a_promise_checked_alone_must_be_the_invariant_that_breaks(tmp_path, fake, monkeypatch):
    """A TypeOK failure in the one-promise config must not count as the promise failing."""
    monkeypatch.setenv("BREAKS", "TypeOK")
    results = check_formal.check(fake, trace=False, formal=spec_dir(tmp_path))
    assert (results[1].name, results[1].ok) == ("Queue (Queue.broken.cfg, Promise alone)", False)
    assert results[1].detail.startswith("wanted Promise broken (exit 12), got exit 12 status invariant: TypeOK")


def test_each_promise_of_the_broken_model_must_fail_on_its_own(tmp_path, fake, monkeypatch):
    """One bug's counterexample must not stand in for another's: a promise main cannot break proves nothing."""
    formal = spec_dir(tmp_path)
    for name in ("Queue.cfg", "Queue.broken.cfg"):
        (formal / name).write_text((formal / name).read_text().replace("TypeOK Promise", "TypeOK Promise Order"))
    monkeypatch.setenv("KEPT", "Order")
    results = {r.name: r.ok for r in check_formal.check(fake, trace=False, formal=formal)}
    assert results == {
        "Queue (Queue.cfg)": True,
        "Queue (Queue.broken.cfg, Promise alone)": True,
        "Queue (Queue.broken.cfg, Order alone)": False,
    }
    broken = formal / "Queue.broken.cfg"
    broken.write_text("\\* main keeps: Order (it is the same on main)\n" + broken.read_text())
    assert check_formal.lint(formal) == []
    assert all(r.ok for r in check_formal.check(fake, trace=False, formal=formal))


@pytest.mark.parametrize("lie", ["Queue.cfg", "Queue.broken.cfg"])
def test_a_model_that_answers_the_wrong_way_fails(tmp_path, fake, monkeypatch, lie):
    """A fixed model that breaks a promise is a bug; a model of main that passes proves nothing about the fix."""
    monkeypatch.setenv("LIE", lie)
    results = check_formal.check(fake, trace=False, formal=spec_dir(tmp_path))
    assert [r.ok for r in results if lie in r.name] == [False]


def test_a_trace_fixture_must_give_its_exit(tmp_path, fake, monkeypatch):
    formal = spec_dir(tmp_path)
    (formal / "run.jsonl").write_text("{}\n")
    monkeypatch.setattr(check_formal, "FIXTURES", [("run.jsonl", "Queue", "Queue.cfg", 20, None)])
    monkeypatch.setenv("CONFORM_EXIT", "0")
    assert check_formal.check(fake, trace=False, formal=formal)[-1].ok is False
    monkeypatch.setenv("CONFORM_EXIT", "20")
    assert check_formal.check(fake, trace=False, formal=formal)[-1].ok is True


def test_a_regression_fixture_must_break_the_invariant_it_is_for(tmp_path, fake, monkeypatch):
    """One bug's trace must not stand in for another's: exit 12 for some other broken rule is a failure."""
    formal = spec_dir(tmp_path)
    for name in ("Queue.cfg", "Queue.broken.cfg"):
        (formal / name).write_text((formal / name).read_text().replace("TypeOK Promise", "TypeOK Promise Order"))
    (formal / "run.jsonl").write_text("{}\n")
    monkeypatch.setattr(check_formal, "FIXTURES", [("run.jsonl", "Queue", "Queue.broken.cfg", 12, "Promise")])
    monkeypatch.setenv("CONFORM_EXIT", "12")
    monkeypatch.setenv("CONFORM_BREAKS", "Promise")
    result = check_formal.check(fake, trace=False, formal=formal)[-1]
    assert (result.ok, result.detail) == (True, "exit 12, breaks Promise, as expected")
    monkeypatch.setenv("CONFORM_BREAKS", "Order")
    result = check_formal.check(fake, trace=False, formal=formal)[-1]
    assert (result.ok, result.detail) == (False, "wanted Promise broken (exit 12), got exit 12 breaking Order")


@pytest.mark.parametrize(
    ("fixture", "problem"),
    [
        (("run.jsonl", "Queue", "Queue.broken.cfg", 12, None), "run.jsonl under Queue.broken.cfg: exit 12 must name"),
        (("run.jsonl", "Queue", "Queue.broken.cfg", 12, "TypeOK"), "run.jsonl under Queue.broken.cfg: TypeOK is not"),
        (("run.jsonl", "Queue", "Queue.broken.cfg", 12, "Gone"), "run.jsonl under Queue.broken.cfg: Gone is not"),
        (("run.jsonl", "Queue", "Queue.cfg", 20, "Promise"), "run.jsonl under Queue.cfg: only an exit 12 names"),
    ],
)
def test_a_fixture_names_a_promise_of_its_config_exactly_when_it_must_break_one(
    tmp_path, fixture, problem, monkeypatch
):
    formal = spec_dir(tmp_path)
    (formal / "run.jsonl").write_text("{}\n")
    monkeypatch.setattr(check_formal, "FIXTURES", [fixture])
    problems = check_formal.lint(formal)
    assert len(problems) == 1 and problems[0].startswith(f"trace fixture {problem}"), problems


def live_runs(tmp_path):
    for name in check_formal.LIVE_RUNS:
        (tmp_path / f"{name}.jsonl").write_text("{}\n")
    return tmp_path


@pytest.mark.parametrize(
    ("fixed", "exits", "ok"),
    [
        (False, {"HeldWrites": "20", "HeldWrites_broken": "12"}, [True, True, True]),  # main still drops the write
        (False, {"HeldWrites": "0", "HeldWrites_broken": "20"}, [True, False, False]),  # fixed, but the pin says not
        (True, {"HeldWrites": "0"}, [True, True]),
        (True, {"HeldWrites": "20"}, [True, False]),  # the fix was undone
        # main's run breaks a promise, but not the one the dropped write breaks
        (False, {"HeldWrites": "20", "HeldWrites_broken": "12", "BREAKS": "NoLostWrite"}, [True, True, False]),
    ],
)
def test_the_race_run_must_match_what_the_pin_says_held_ts_does(tmp_path, fake, monkeypatch, fixed, exits, ok):
    monkeypatch.setattr(check_formal, "HELD_DROP_FIXED", fixed)
    exits = dict(exits)
    monkeypatch.setenv("CONFORM_BREAKS", exits.pop("BREAKS", check_formal.HELD_DROP_BREAKS))
    for stem, code in exits.items():
        monkeypatch.setenv(f"CONFORM_clear_during_flush__{stem}", code)
    formal = spec_dir(tmp_path, ("HeldWrites",))
    results = check_formal.live_results(fake, live_runs(tmp_path), formal)
    assert [r.ok for r in results] == ok


def test_a_fixed_queue_under_the_old_pin_says_what_to_change(tmp_path, fake, monkeypatch):
    monkeypatch.setattr(check_formal, "HELD_DROP_FIXED", False)
    monkeypatch.setenv("CONFORM_clear_during_flush__HeldWrites", "0")
    results = check_formal.live_results(fake, live_runs(tmp_path), spec_dir(tmp_path, ("HeldWrites",)))
    assert results[1].detail == "held.ts now keeps the write: set HELD_DROP_FIXED = True in scripts/check_formal.py"


def test_a_run_past_the_time_limit_is_not_checked_and_the_rest_still_run(tmp_path, fake, monkeypatch):
    real = check_formal.subprocess.run

    def slow_broken(cmd, **kw):
        if any(str(part).endswith(".broken.cfg") for part in cmd):
            raise check_formal.subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        return real(cmd, **kw)

    monkeypatch.setattr(check_formal.subprocess, "run", slow_broken)
    results = check_formal.check(fake, trace=False, formal=spec_dir(tmp_path))
    assert [(r.name, r.ok) for r in results] == [
        ("Queue (Queue.cfg)", True),
        ("Queue (Queue.broken.cfg, Promise alone)", None),
    ]
    assert "ran past" in results[1].detail


def test_a_trace_that_cannot_be_recorded_is_not_checked_never_passed(tmp_path, fake):
    results = check_formal.check(fake, trace=True, formal=spec_dir(tmp_path), root=tmp_path)
    assert [(r.name, r.ok) for r in results[-3:]] == [
        ("held.ts trace", None),
        ("stream.ts trace", None),
        ("session.ts trace", None),
    ]


def test_no_trace_records_no_harness(tmp_path, fake, monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("a harness ran under --no-trace")

    monkeypatch.setattr(check_formal, "record_trace", refuse)
    names = [r.name for r in check_formal.check(fake, trace=False, formal=spec_dir(tmp_path), root=tmp_path)]
    assert not [n for n in names if n.endswith(" trace")]


def test_each_web_model_has_a_harness_with_its_own_prefix():
    by_spec = {h.spec: h for h in check_formal.HARNESSES}
    assert sorted(by_spec) == ["HeldWrites", "LiveStream", "TicoWebCallLifecycle"]
    assert len({h.prefix for h in check_formal.HARNESSES}) == 3
    for harness in check_formal.HARNESSES:
        assert (check_formal.ROOT / "web" / harness.test).is_file()
        assert (check_formal.FORMAL / f"{harness.spec}.cfg").is_file()


# A stand-in for vitest: it prints what the harness would print, only when the harness's env names it.
FAKE_VITEST = """#!{python}
import os, sys
if os.environ.get("VITE_LIVE_STREAM_TRACE") == "1":
    print('LIVE_STREAM_TRACE lifecycle {{"state":{{"es":false}}}}')
    print('HELD_TRACE queue {{"state":{{"held":0}}}}')
    if os.environ.get("ALL_RUNS"):
        print('LIVE_STREAM_TRACE races {{"state":{{"es":false}}}}')
sys.exit(int(os.environ.get("VITEST_EXIT", "0")))
"""

STREAM = next(h for h in check_formal.HARNESSES if h.spec == "LiveStream")


def fake_web(tmp_path):
    exe = tmp_path / "web" / "node_modules" / ".bin" / "vitest"
    exe.parent.mkdir(parents=True)
    exe.write_text(FAKE_VITEST.format(python=sys.executable))
    exe.chmod(0o755)
    out = tmp_path / "out"
    out.mkdir()
    return out


def test_a_harness_writes_each_of_its_runs_and_nothing_of_another(tmp_path, monkeypatch):
    out = fake_web(tmp_path)
    monkeypatch.setenv("ALL_RUNS", "1")
    check_formal.record_trace(STREAM, out, root=tmp_path)
    assert sorted(p.name for p in out.iterdir()) == ["lifecycle.jsonl", "races.jsonl"]
    assert (out / "lifecycle.jsonl").read_text() == '{"state":{"es":false}}\n'


@pytest.mark.parametrize(
    ("env", "why"), [({}, "printed runs ['lifecycle']"), ({"ALL_RUNS": "1", "VITEST_EXIT": "1"}, "")]
)
def test_a_harness_that_fails_or_misses_a_run_fails(tmp_path, monkeypatch, env, why):
    out = fake_web(tmp_path)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(RuntimeError, match="the stream.ts trace test failed") as raised:
        check_formal.record_trace(STREAM, out, root=tmp_path)
    assert why in str(raised.value)


@pytest.mark.parametrize(("exits", "ok"), [({}, [True, True]), ({"races": "20"}, [True, False])])
def test_every_stream_and_call_run_must_conform_to_the_fixed_model(tmp_path, fake, monkeypatch, exits, ok):
    for stem, code in exits.items():
        monkeypatch.setenv(f"CONFORM_{stem}__LiveStream", code)
    formal = spec_dir(tmp_path, ("LiveStream",))
    for name in STREAM.runs:
        (tmp_path / f"{name}.jsonl").write_text("{}\n")
    results = check_formal.harness_results(fake, STREAM, tmp_path, formal)
    assert [(r.name, r.ok) for r in results] == list(
        zip([f"conform {n}.jsonl to LiveStream (LiveStream.cfg)" for n in STREAM.runs], ok, strict=True)
    )


def test_offline_never_downloads(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / "npx").write_text("#!/bin/sh\n")
    (tmp_path / "npx").chmod(0o755)
    with pytest.raises(check_formal.Missing):
        check_formal.find_everystate(True, root=tmp_path)
    assert check_formal.find_everystate(False, root=tmp_path) == ["npx", "--yes", f"everystate@{check_formal.VERSION}"]


def test_an_installed_everystate_comes_before_npx(tmp_path, monkeypatch, fake):
    monkeypatch.setenv("PATH", str(Path(fake[0]).parent))
    assert check_formal.find_everystate(False, root=tmp_path) == fake


def test_each_run_is_its_printed_observations_in_order():
    output = (
        "stdout | src/data/held.trace.test.ts > records a run\n"
        'HELD_TRACE queue {"state":{"held":0}}\n'
        "some other log\n"
        'HELD_TRACE clear-during-flush {"state":{"held":0}}\n'
        'HELD_TRACE queue {"action":"Hold","params":["w1"],"state":{"held":1}}\n'
    )
    assert check_formal.trace_lines(output) == {
        "queue": '{"state":{"held":0}}\n{"action":"Hold","params":["w1"],"state":{"held":1}}\n',
        "clear-during-flush": '{"state":{"held":0}}\n',
    }
    assert check_formal.trace_lines(output, "LIVE_STREAM_TRACE") == {}
    stream = 'CALL_TRACE sign-out {"state":{"phase":"idle"}}\nLIVE_STREAM_TRACE races {"action":"Wake"}\n'
    assert check_formal.trace_lines(stream, "CALL_TRACE") == {"sign-out": '{"state":{"phase":"idle"}}\n'}
