"""CI selection cannot omit uncertain work or turn an empty/red test run green."""

import ast
from collections import Counter
from contextlib import nullcontext
from functools import partial
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from types import SimpleNamespace
import weakref

import pytest
import yaml

from backend import test_receipts
from scripts import flake_detect
from scripts import pr_checks as checks

ROOT = Path(__file__).resolve().parents[2]


def test_import_roots_include_nested_suites_and_exclude_relative_imports():
    tree = ast.parse("""
class Worker:
    async def run(self, event):
        try:
            match event:
                case True:
                    import example.one as one, another
        except Exception:
            from recovery.handlers import retry
        else:
            from .relative import helper
        finally:
            from cleanup import finish
""")
    assert checks.imported_roots(tree) == {"example", "another", "recovery", "cleanup"}


@pytest.fixture(scope="module")
def repo_map():
    return checks.DependencyMap(ROOT)


@pytest.fixture
def mapped(monkeypatch, repo_map):
    """Selections on this checkout reuse one measured map; temporary trees build their own."""
    build = checks.DependencyMap
    monkeypatch.setattr(
        checks, "DependencyMap", lambda root, workers=1: repo_map if root == ROOT else build(root, workers=workers)
    )


def fake_collection(monkeypatch, collected):
    """prepare's collections, from `collected()`: collect() (the whole suite, for main or a schedule) gives it all, and
    collect_files() (a pull request's or queue group's selected files) gives its counts for the files it is asked."""
    monkeypatch.setattr(checks, "collect", collected)
    monkeypatch.setattr(
        checks, "collect_files", lambda files: Counter({f: n for f, n in collected().items() if f in files})
    )


def test_diff_facts_change_selects_its_tests(repo_map):
    changed = ["scripts/diff_facts.py"]
    test = "scripts/tests/test_diff_facts.py"
    assert test in repo_map.run_by[changed[0]]
    picked = checks.selection(changed, graph=repo_map)
    assert test in picked["python"]
    assert test in checks.narrow(picked, changed, "pull_request", graph=repo_map)["python"]


def test_uncertain_changes_run_the_smoke_set_never_everything(mapped):
    smoke_tests = checks.smoke(ROOT)
    for changed in (
        ["conftest.py"],
        ["backend/tests/conftest.py"],
        ["requirements.txt"],
        ["pytest.ini"],
        ["package-lock.json"],
        ["backend/missing.py"],
        [],
    ):
        plan = checks.selection(changed)
        assert plan["python"] is not None, changed
        assert set(smoke_tests) <= set(plan["python"]) and plan["uncertain"], changed
    assert checks.selection(["docs/missing.md"])["python"] is not None
    main = checks.selection(["backend/task_engine.py"], "push")
    assert main["python"] is None and main["caddy"]
    assert checks.selection(["runner-rs/harnesses/codex.toml"])["conformance"]
    assert checks.selection(["runner-rs/src/sessions.rs"])["conformance"]
    assert checks.selection(["backend/harness_actions.py"])["conformance"]


def test_measured_groups_cover_files_once_and_do_not_repeat_the_old_count_imbalance(tmp_path):
    counts = Counter({"a.py": 1, "b.py": 1, "c.py": 1, "d.py": 100, "new.py": 1})
    times = {"a.py": 12, "b.py": 11, "c.py": 10, "d.py": 1}
    split, loads = checks.groups(counts, times, total=4)
    assert sorted(sum(split, [])) == sorted(counts)
    assert max(loads) <= 12 and len(split) == 4
    assert checks.groups(counts, times, total=4) == (split, loads)
    checks.groups(counts, {"a.py": float("nan"), "b.py": -1, "c.py": "text"})
    xml = tmp_path / "python-1.xml"
    xml.write_text(
        '<testsuites><testsuite><testcase file="a.py" time="2.5"/>'
        '<testcase file="a.py" time="1.5"/><testcase file="b.py" time="3"/>'
        '</testsuite></testsuites>'
    )
    assert checks.durations([xml]) == {"a.py": 4, "b.py": 3}


def test_durations_use_only_the_initial_python_report(tmp_path, monkeypatch):
    report = '<testsuite><testcase file="a.py" time="2"/></testsuite>'
    for suffix in ("", "-retry", "-base"):
        source(tmp_path, f"ci-results/python-1{suffix}.xml", report)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["pr_checks.py", "durations"])
    assert checks.main() == 0
    assert json.loads((tmp_path / "durations.json").read_text()) == {"a.py": 2}


def test_a_plan_packs_by_the_seconds_the_last_green_queue_groups_measured_averaged_per_file(tmp_path, monkeypatch):
    """One group's seconds for a file swing by 2x, so the plan averages the groups it restored (a file one group did not
    run keeps the others' figure), and the queue's own timings job saves what the next plans read."""
    a, b = "backend/tests/test_a.py", "backend/tests/test_b.py"
    picked = {"python": [a, b], "caddy": False, "conformance": False, "rust": [], "contracts": False}
    monkeypatch.setattr(checks, "selection", lambda *args, **kwargs: dict(picked))
    monkeypatch.setattr(checks, "changed_files", lambda *args, **kwargs: [])
    monkeypatch.setattr(checks, "image_checks", lambda changed: None)
    fake_collection(monkeypatch, lambda: Counter({a: 1, b: 1}))
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    for run, seconds in (("101", {a: 100.0, b: 10.0}), ("102", {a: 300.0, b: "text"}), ("103", {})):
        (tmp_path / "previous" / run).mkdir(parents=True)
        (tmp_path / "previous" / run / "durations.json").write_text(json.dumps(seconds))
    plan = checks.prepare("merge_group", "base", tmp_path / "plan.json", tmp_path / "previous", head="head")
    assert plan["timed_files"] == 2 and sum(plan["estimated_seconds"]) == 210.0  # a: (100 + 300) / 2, b: 10

    jobs = workflow_jobs()["jobs"]
    restore = next(s for s in jobs["plan"]["steps"] if s.get("name", "").startswith("Restore measured timings"))
    for part in ("--workflow pr-checks.yml", "--event merge_group", "--status success", "--name queue-timings"):
        assert part in restore["run"], part
    select = next(s for s in jobs["plan"]["steps"] if s.get("id") == "plan")
    assert "--timings previous-timings --light" in select["run"]
    saved = {step.get("name") or step.get("uses", ""): step for step in jobs["timings"]["steps"]}
    assert saved["Per-file seconds for the next plans"]["run"] == "python3 scripts/pr_checks.py durations"
    upload = next(step for name, step in saved.items() if name.startswith("actions/upload-artifact@"))
    assert upload["with"]["name"] == "queue-timings" and upload["with"]["path"] == "durations.json"
    assert all(step.get("continue-on-error") for step in (saved["Per-file seconds for the next plans"], upload))


def test_a_light_plan_collects_only_the_files_it_selected_after_a_map_built_in_workers(tmp_path, monkeypatch):
    """The whole suite's collection held every plan back by about a minute; the test collection job runs it beside the
    tests now. A pull request's or queue group's plan builds its map in MAP_WORKERS processes, then collects only what
    it selected, and nothing for a selection with no Python test."""
    order = []

    def whole_suite():
        raise AssertionError("a light plan never collects the whole suite")

    monkeypatch.setattr(checks, "collect", whole_suite)
    monkeypatch.setattr(checks, "collect_files", lambda files: order.append(("collect", files)) or Counter(files))
    monkeypatch.setattr(checks, "DependencyMap", lambda root, workers=1: order.append(("map", workers)) or "graph")
    monkeypatch.setattr(checks, "changed_files", lambda base, head="HEAD", only=None: [] if only else ["backend/x.py"])
    monkeypatch.setattr(checks, "script_changes", lambda base, head, changed, root=None: [])
    monkeypatch.setattr(checks, "image_checks", lambda changed: None)
    monkeypatch.setattr(checks, "narrow", lambda picked, *args, **kwargs: picked)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    picked = {"python": ["backend/tests/test_a.py"], "caddy": False, "conformance": False, "rust": []}
    monkeypatch.setattr(checks, "selection", lambda *args, **kwargs: {**picked, "contracts": False})
    for event in ("pull_request", "merge_group"):
        order.clear()
        monkeypatch.setattr(checks, "merge_parent", lambda base: base)
        plan = checks.prepare(event, "base", tmp_path / "plan.json", head="head", light=True)
        assert order == [("map", checks.MAP_WORKERS), ("collect", ["backend/tests/test_a.py"])]
        assert plan["python"] == ["backend/tests/test_a.py"]
    order.clear()
    picked["python"] = []
    checks.prepare("merge_group", "base", tmp_path / "plan.json", head="head", light=True)
    assert order == [("map", checks.MAP_WORKERS)]


def test_collect_files_collects_by_path_and_a_selection_of_slow_tests_alone_is_empty_not_an_error(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -m 'not slow'\nmarkers =\n    slow: slow\n")
    (tmp_path / "test_fast.py").write_text("def test_one(): pass\ndef test_two(): pass\n")
    (tmp_path / "test_slow.py").write_text("import pytest\npytestmark = pytest.mark.slow\ndef test_one(): pass\n")
    (tmp_path / "test_broken.py").write_text("import gone_module\ndef test_one(): pass\n")
    assert checks.collect_files(["test_fast.py", "test_slow.py"], root=tmp_path) == Counter({"test_fast.py": 2})
    assert checks.collect_files(["test_slow.py"], root=tmp_path) == Counter()
    with pytest.raises(RuntimeError, match="gone_module"):
        checks.collect_files(["test_fast.py", "test_broken.py"], root=tmp_path)


def test_the_map_built_in_forked_workers_is_the_map_built_in_one_process(tmp_path):
    """The plan's map is built in MAP_WORKERS processes, each scanning a share of the files; merged, it must be exactly
    the one-process map (every edge, fixture, name and command), or a selection would differ by where it was planned."""
    if "fork" not in __import__("multiprocessing").get_all_start_methods():
        pytest.skip("no fork on this platform: the plan builds its map in one process here")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "conftest.py").write_text(
        "import pytest\n@pytest.fixture\ndef engine():\n    from pkg import mod0\n    return mod0\n"
    )
    for i in range(60):
        (tmp_path / "pkg" / f"mod{i}.py").write_text(f"from pkg import mod{(i + 1) % 60}\nDATA = 'docs/page{i}.md'\n")
        (tmp_path / "tests" / f"test_mod{i}.py").write_text(
            f"from pathlib import Path\nfrom pkg import mod{i}\n"
            f"def test_x(engine): Path('docs/page{i}.md').read_text()\n"
        )
        (tmp_path / "docs").mkdir(exist_ok=True)
        (tmp_path / "docs" / f"page{i}.md").write_text("text\n")
    (tmp_path / "run.sh").write_text("#!/bin/sh\npython -m pkg.mod3 docs/page4.md\n")
    (tmp_path / "broken.py").write_text("def (:\n")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    # In a process of its own: a test worker runs threads, and forking one is a warning, which this suite makes an error.
    compare = (
        "import sys\n"
        "from pathlib import Path\n"
        "from scripts import pr_checks as checks\n"
        "checks.MAP_MIN_FILES = 10\n"
        "root = Path(sys.argv[1])\n"
        "one, forked = checks.DependencyMap(root), checks.DependencyMap(root, workers=3)\n"
        "scratch = {'values', 'consts'}  # one file's scan state, read only while that file is scanned\n"
        "names = [n for n in vars(one) if not n.startswith('_') and n not in scratch]\n"
        "assert [n for n in names if getattr(forked, n) != getattr(one, n)] == [], 'the maps differ'\n"
        "assert forked.unparsed == {'broken.py'} and forked.runs['tests/test_mod7.py']\n"
        "assert forked.affected(['pkg/mod5.py']) == one.affected(['pkg/mod5.py'])\n"
        "print(len(names), 'attributes equal')\n"
    )
    result = subprocess.run(
        [sys.executable, "-W", "error", "-c", compare, str(tmp_path)], cwd=ROOT, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "attributes equal" in result.stdout


def test_plan_keeps_full_collection_on_main_and_conftest_and_never_runs_bare_pytest(tmp_path, monkeypatch, mapped):
    files = {
        "backend/tests/test_task_engine.py": 2,
        "backend/tests/test_auth.py": 10,
        "backend/tests/test_api.py": 30,
        "scripts/tests/test_release_checks.py": 6,
        "backend/tests/test_health.py": 1,
        "backend/tests/test_system_routines.py": 1,
        "backend/tests/test_scheduler.py": 1,
    }
    fake_collection(monkeypatch, lambda: Counter(files))
    imaged = []
    monkeypatch.setattr(checks, "image_checks", lambda changed: imaged.append(changed))
    monkeypatch.setattr(
        checks, "changed_files", lambda base, head="HEAD", only=None: [] if only else ["backend/task_engine.py"]
    )
    target = tmp_path / "plan.json"
    timing_dir = tmp_path / "previous" / "pr-python-timings-python-1"
    timing_dir.mkdir(parents=True)
    (timing_dir / "durations.json").write_text(json.dumps({"backend/tests/test_task_engine.py": 100}))
    focused = checks.prepare("pull_request", "base", target, timing_dir.parent)
    assert imaged == [["backend/task_engine.py"]]
    assert focused["timed_files"] == 1
    assert (
        sorted(sum([j["files"] for j in focused["matrix"]["include"] if j["suite"].startswith("python-")], []))
        == sorted(set(checks.selection(["backend/task_engine.py"])["python"]) & set(files))
        == sorted(files)
    )
    main = checks.prepare("push", "base", target)
    groups = [j for j in main["matrix"]["include"] if j["suite"].startswith("python-")]
    # 48 measured seconds fit one VM; the time target, not a fixed count, sets the number of groups.
    assert len(groups) == 1 and sorted(sum([j["files"] for j in groups], [])) == sorted(files)
    monkeypatch.setattr(checks, "changed_files", lambda base, head="HEAD", only=None: [] if only else ["conftest.py"])
    # A root conftest runs the smoke set and the tests that name it, never all of the tests below it.
    conftest_python = checks.prepare("pull_request", "base", target)["python"]
    assert set(checks.smoke(ROOT)) & set(files) <= set(conftest_python) <= set(files)
    monkeypatch.setattr(checks, "ROOT", tmp_path)
    calls = []
    monkeypatch.setattr(
        checks.subprocess, "run", lambda command, **kw: calls.append(command) or SimpleNamespace(returncode=1)
    )
    focused["matrix"] = {"include": [{"suite": "python-1", "files": ["backend/tests/test_task_engine.py"]}]}
    target.write_text(json.dumps(focused))
    # Missing selected paths fail before subprocess starts, rather than widening to an implicit full run.
    with pytest.raises(RuntimeError, match="nonempty"):
        checks.run(target, "python-1")
    assert not calls
    (tmp_path / "backend/tests").mkdir(parents=True)
    (tmp_path / "backend/tests/test_task_engine.py").touch()
    assert checks.run(target, "python-1") == 1
    assert calls[-1][-1] == "backend/tests/test_task_engine.py"
    monkeypatch.setattr(checks.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    (tmp_path / "ci-results/python-1.xml").write_text('<testsuite><testcase><skipped/></testcase></testsuite>')
    with pytest.raises(RuntimeError, match="skip every test"):
        checks.run(target, "python-1")


def test_contract_inputs_run_even_without_a_static_dependency_and_deletions_run_too(tmp_path):
    # A new tool, response field or command reference can change the contract without a Python import edge.
    smoke_tree(tmp_path)
    for name in (
        "backend/routes/tasks.py",
        "clients/hubtools.py",
        "clients/hubcli.py",
        "templates/bot/role.md",
        "skills/sample/SKILL.md",
        "backend/company_file/roles.json",
        "e2e/goldens/events.json",
        "roles/ops.md",
        "company/about.md",
        "companies/acme.yaml",
    ):
        source(tmp_path, name, "")
        assert checks.selection([name], root=tmp_path)["contracts"], name
    # Removing a template must still catch refusal entries that have become stale.
    (tmp_path / "templates/bot/role.md").unlink()
    assert checks.selection(["templates/bot/role.md"], root=tmp_path)["contracts"]
    source(tmp_path, "web/src/unrelated.ts", "")
    assert not checks.selection(["web/src/unrelated.ts"], root=tmp_path)["contracts"]
    assert not checks.selection(["README.md"], root=tmp_path)["contracts"]
    # An empty diff runs the smoke set, which has no contract test; the contracts job follows its inputs only.
    assert not checks.selection([], root=tmp_path)["contracts"]
    assert checks.selection(["README.md"], event="push", root=tmp_path)["contracts"]


def test_contract_job_survives_default_deselection_and_runs_slow_tests_in_parallel(tmp_path, monkeypatch):
    # Default collection has one fast MCP test and no golden tests. The contracts job must bypass that filter.
    picked = {
        "python": list(checks.CONTRACT_TESTS),
        "caddy": True,
        "conformance": False,
        "rust": [],
        "contracts": True,
    }
    monkeypatch.setattr(checks, "selection", lambda *a, **kw: dict(picked))
    monkeypatch.setattr(checks, "changed_files", lambda *a, **kw: [])
    fake_collection(monkeypatch, lambda: Counter({checks.CONTRACT_TESTS[0]: 1}))
    target = tmp_path / "plan.json"
    plan = checks.prepare("pull_request", "base", target)
    jobs = plan["matrix"]["include"]
    assert plan["python"] == [checks.CONTRACT_TESTS[0]]
    assert jobs == [
        {"suite": "python-1", "files": [checks.CONTRACT_TESTS[0]]},
        {"suite": "contracts", "files": list(checks.CONTRACT_TESTS)},
    ]
    # Even a plan with no default tests must retain the contracts job.
    fake_collection(monkeypatch, Counter)
    assert checks.prepare("pull_request", "base", target)["matrix"]["include"] == [jobs[1]]
    for name in checks.CONTRACT_TESTS:
        source(tmp_path, name, "")
    monkeypatch.setattr(checks, "ROOT", tmp_path)
    calls = []
    monkeypatch.setattr(
        checks.subprocess, "run", lambda command, **kw: calls.append(command) or SimpleNamespace(returncode=1)
    )
    assert checks.run(target, "contracts") == 1  # A red contract fails the matrix and the required timings gate.
    assert calls == [
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-n",
            str(checks.WORKERS),
            *checks.PYTEST_FLAGS,
            "-o",
            "junit_family=xunit1",
            "--junitxml=ci-results/contracts.xml",
            "-m",
            "slow",
            *checks.CONTRACT_TESTS,
        ]
    ]
    monkeypatch.setattr(checks.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    report = tmp_path / "ci-results/contracts.xml"
    report.write_text("<testsuite><testcase><skipped/></testcase></testsuite>")
    with pytest.raises(RuntimeError, match="skip every test"):
        checks.run(target, "contracts")
    report.write_text("<testsuite><testcase/></testsuite>")
    assert checks.run(target, "contracts") == 0


def test_rust_crates_run_cargo_test_when_their_inputs_change_and_a_red_crate_fails_the_job(
    tmp_path, monkeypatch, mapped
):
    for changed, crates in (
        (["runner-rs/src/state.rs"], ["runner-rs"]),
        (["relay-rs/src/gateway.rs"], ["relay-rs"]),
        (["runner_support/redact.py"], ["runner-rs"]),
        (["runner-rs/Cargo.lock", "relay-rs/Cargo.lock"], ["relay-rs", "runner-rs"]),
        (["backend/tests/fixtures/gateway_enroll_contract.json"], ["runner-rs"]),
    ):
        for event in ("pull_request", "push"):
            plan = checks.selection(changed, event)
            assert plan["rust"] == crates and plan["conformance"], (changed, event)
    for changed in (["backend/harness_actions.py"], ["backend/task_engine.py"], ["web/src/main.tsx"], []):
        assert checks.selection(changed)["rust"] == [] and checks.selection(changed, "push")["rust"] == []
    fake_collection(monkeypatch, lambda: Counter({"backend/tests/test_task_engine.py": 1}))
    monkeypatch.setattr(
        checks,
        "changed_files",
        lambda base, head="HEAD", only=None: [] if only else ["relay-rs/src/gateway.rs", "runner-rs/src/state.rs"],
    )
    target = tmp_path / "plan.json"
    jobs = checks.prepare("pull_request", "base", target)["matrix"]["include"]
    # Two VMs side by side: conformance builds the runner and drives it, the crates' own tests run apart.
    assert {"suite": "conformance", "files": [checks.CONFORMANCE]} in jobs
    assert {"suite": "rust-tests", "files": [], "crates": ["relay-rs", "runner-rs"], "history": True} in jobs

    monkeypatch.setattr(checks, "ROOT", tmp_path)
    (tmp_path / "runner_support/tests").mkdir(parents=True)
    (tmp_path / checks.CONFORMANCE).touch()
    (tmp_path / "ci-results").mkdir()
    (tmp_path / "ci-results/conformance.xml").write_text("<testsuite><testcase/></testsuite>")
    calls = []

    def fake(command, cwd, env=None, check=False):
        calls.append((command, cwd, env and env["CARGO_TARGET_DIR"]))
        return SimpleNamespace(returncode=101 if cwd == tmp_path / "relay-rs" else 0)

    monkeypatch.setattr(checks.subprocess, "run", fake)
    monkeypatch.setattr(checks.shutil, "which", lambda name: "/usr/bin/cargo")
    # relay-rs is red: runner-rs still runs, no pytest does, and the job fails.
    assert checks.run(target, "rust-tests") == 1
    assert [c[:2] for c in calls] == [
        (["cargo", "test", "--locked"], tmp_path / "relay-rs"),
        (["cargo", "test", "--locked"], tmp_path / "runner-rs"),
    ]
    assert [c[2] for c in calls] == [
        str(tmp_path / "runner-rs/target/relay-rs"),
        str(tmp_path / "runner-rs/target"),
    ]
    calls.clear()
    assert checks.run(target, "conformance") == 0
    assert calls[0][0][-1] == checks.CONFORMANCE and len(calls) == 1
    # An incremental release plan keeps both on one VM: a red crate fails it after conformance has run.
    target.write_text(
        json.dumps(
            {"jobs": [{"name": "conformance", "files": [checks.CONFORMANCE], "crates": ["relay-rs", "runner-rs"]}]}
        )
    )
    calls.clear()
    assert checks.run(target, "conformance") == 1
    assert [c[0][0] for c in calls[:2]] == ["cargo", "cargo"] and calls[2][0][-1] == checks.CONFORMANCE
    monkeypatch.setattr(checks.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="cargo is not installed"):
        checks.run(target, "conformance")


@pytest.mark.slow
def test_install_retry_is_bounded_and_warm_browser_or_python_never_downloads_apt(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls"
    env = {
        **os.environ,
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
        "RUNNER_TEMP": str(tmp_path),
        "CALL_LOG": str(log),
    }

    def stub(name, body):
        f = bin_dir / name
        f.write_text("#!/bin/bash\n" + body + "\n")
        f.chmod(0o755)

    stub("timeout", 'echo "$*" >> "$CALL_LOG"; exit 1')
    result = subprocess.run(["bash", str(ROOT / "scripts/ci_install.sh"), "python"], env=env, capture_output=True)
    assert result.returncode == 1
    attempts = log.read_text().splitlines()
    assert len(attempts) == 2 and all("--kill-after=10s 300s" in a for a in attempts)
    log.write_text("")
    stub("python3", "if [ \"${1:-}\" = - ]; then printf 'liba\\nlibb\\n'; fi")
    venv = tmp_path / "venv/bin"
    venv.mkdir(parents=True)
    (venv / "python").write_text('#!/bin/bash\nexit 0\n')
    (venv / "python").chmod(0o755)
    for name in ("sudo", "npm", "npx"):
        stub(name, f'echo "{name} $*" >> "$CALL_LOG"')
    stub("dpkg-query", "")  # the snapshot's before/after package lists; empty under the stubs
    cache = tmp_path / "playwright-system"
    cache.mkdir()
    (cache / "installed.tar").touch()
    for suite in ("python", "browser", "types", "python-3", "contracts-2", "conformance", "rust-tests"):
        log.write_text("")
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/ci_install.sh"), "--once", suite], env=env, capture_output=True
        )
        assert result.returncode == 0, result.stderr.decode()
        calls = log.read_text()
        assert "apt-get" not in calls and "--with-deps" not in calls  # a restored snapshot never contacts apt
        if suite in ("types", "python-3", "contracts-2", "conformance", "rust-tests"):
            # The venv alone: no npm (a test leg's Python tests never read the root packages), no system packages.
            assert calls == "", suite
        elif suite == "python":
            # npm alone: the UI build went with the old web app (ui/).
            assert calls.splitlines() == ["npm ci --fetch-retries=1 --no-audit --no-fund --prefer-offline"]
        else:
            lines = calls.splitlines()
            unpack = lines.index(f"sudo tar -xpf {cache}/installed.tar -C /")
            # The snapshot unpacks beside pip and npm (so their lines interleave in any order), and is in place
            # before the browsers install.
            assert lines.index("sudo ldconfig") > unpack
            assert unpack < next(i for i, line in enumerate(lines) if "playwright install chromium webkit" in line)
    # A cold cache: apt installs the packages (dpkg without fsync), and the snapshot is made from what changed and
    # moved into the cache folder the job saves.
    (cache / "installed.tar").unlink()
    log.write_text("")
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/ci_install.sh"), "--once", "browser"], env=env, capture_output=True
    )
    assert result.returncode == 0, result.stderr.decode()
    lines = log.read_text().splitlines()
    update = next(i for i, line in enumerate(lines) if line.startswith("sudo apt-get") and line.endswith(" update"))
    install = next(i for i, line in enumerate(lines) if "--force-unsafe-io install -y --no-install-recommends" in line)
    assert install > update and lines[install].endswith("liba libb")
    pack = next(i for i, line in enumerate(lines) if line.startswith("sudo tar --no-recursion -cf "))
    work = tmp_path / "playwright-system-work"
    assert lines[pack + 1] == f"sudo mv {work}/installed.tar {cache}/installed.tar"
    assert install < pack < next(i for i, line in enumerate(lines) if "playwright install chromium webkit" in line)


def test_cached_system_packages_match_the_locked_browser_version():
    manifest = json.loads((ROOT / "scripts/playwright-system-packages.json").read_text())
    lock = json.loads((ROOT / "package-lock.json").read_text())
    assert manifest["playwright"] == lock["packages"]["node_modules/playwright-core"]["version"]
    assert manifest["platform"] == "ubuntu24.04-x64"
    assert len(set(manifest["packages"])) == len(manifest["packages"]) > 0


def test_install_keeps_a_restored_venv_that_starts_and_still_installs_the_lock_into_it(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls"
    venv = tmp_path / "venv/bin"
    venv.mkdir(parents=True)

    def stub(path, body):
        path.write_text(f'#!/bin/bash\necho "{path.name} $*" >> "{log}"\n{body}\n')
        path.chmod(0o755)

    for name in ("python3", "npm"):
        stub(bin_dir / name, "")
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path)}
    for starts in (True, False):
        log.write_text("")
        # A restored venv whose interpreter cannot start (`-c ''` fails) is rebuilt; pip runs in both cases.
        stub(venv / "python", "" if starts else 'if [ "$1" = -c ]; then exit 1; fi')
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/ci_install.sh"), "--once", "python"], env=env, capture_output=True
        )
        assert result.returncode == 0, result.stderr.decode()
        calls = log.read_text().splitlines()
        assert any(c.startswith("python -m pip install") and "-r backend/requirements-dev.txt" in c for c in calls)
        assert (f"python3 -m venv --clear {tmp_path}/venv" in calls) is not starts, calls


def test_free_disk_removes_the_unused_sdks_only_under_the_space_a_job_needs(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls"
    (bin_dir / "df").write_text(
        '#!/bin/bash\nif [ "$1" = -h ]; then echo "/dev/root 145G"; else printf "Avail\\n  85G\\n"; fi\n'
    )
    (bin_dir / "sudo").write_text(f'#!/bin/bash\necho "sudo $*" >> "{log}"\n')
    for tool in ("df", "sudo"):
        (bin_dir / tool).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    for need, removes in (("30", False), ("85", False), ("86", True)):
        log.write_text("")
        result = subprocess.run(
            ["bash", str(ROOT / "scripts/ci/free_disk.sh"), need], env=env, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr
        assert "/dev/root 145G" in result.stdout
        assert log.read_text().split() == (
            ["sudo", "rm", "-rf", "/usr/share/dotnet", "/usr/local/lib/android", "/opt/ghc"] if removes else []
        ), need
    assert subprocess.run(["bash", str(ROOT / "scripts/ci/free_disk.sh")], env=env, capture_output=True).returncode


def test_a_route_change_selects_the_contract_tests(repo_map):
    # The spec is generated from the code, so no committed spec file in a route's diff reaches the contract test any more.
    # The route's module reaches it through the app's imports, and the generator reaches it directly.
    for changed in (
        "backend/computers_routes.py",
        "backend/openapi_v2.py",
        "backend/api_contract.py",
        "backend/api_schemas/bots.py",
        "backend/api_answers/tasks.py",
        "backend/modules/channels/calendar/calendar_api.py",  # declares its routes with **api_v2(...) but is not a *_routes.py
    ):
        picked = checks.selection([changed], graph=repo_map)
        assert "backend/tests/test_openapi_v2.py" in picked["python"], changed
        # A light pull request narrows the plan (depth 1, the hub app.py is not followed): the contract test must stay.
        light = checks.narrow(picked, [changed], "pull_request", graph=repo_map)
        assert "backend/tests/test_openapi_v2.py" in light["python"], changed


# Release-only tests a change can break run before it merges (selection rule 7): #3301 taught a command in a playbook
# that only a release-only content sweep read.
TEMPLATES_SWEEP = "backend/tests/test_e2e_templates.py"
# A sweep the release gate runs with an environment of its own, standing in for one in CONTENT_SWEEPS.
ENV_SWEEP = "backend/tests/test_e2e_sweep.py"


def test_a_content_change_turns_on_the_slow_sweep_that_reads_it_on_a_pull_request_and_in_the_queue(repo_map):
    for changed, sweeps in (
        (["templates/catalog/seo-owner/playbooks/find-ideas.md"], [TEMPLATES_SWEEP]),
        (["skills/tico-tickets/SKILL.md"], []),
        (["clients/catalog.py"], [TEMPLATES_SWEEP]),
        (["backend/health.py"], []),
    ):
        for event in ("pull_request", "merge_group"):
            picked = checks.narrow(checks.selection(changed, event, graph=repo_map), changed, event, graph=repo_map)
            assert picked["sweeps"] == sweeps, (changed, event)
            # A sweep runs in the contracts job; a path the contracts already follow keeps them as before.
            assert picked["contracts"] == (bool(sweeps) or changed[0].startswith(checks.CONTRACT_INPUTS)), changed


def test_the_contracts_job_carries_a_sweeps_environment_and_an_unswept_change_keeps_todays_job(tmp_path, monkeypatch):
    monkeypatch.setitem(checks.CONTENT_SWEEPS, ENV_SWEEP, (("e2e/sweep/",), {"TICO_SWEEP_ALL": "1"}))
    picked = {"python": [], "caddy": True, "conformance": False, "rust": [], "contracts": True}
    monkeypatch.setattr(checks, "changed_files", lambda *a, **kw: [])
    fake_collection(monkeypatch, Counter)
    target = tmp_path / "plan.json"
    for sweeps, job in (
        ([], {"suite": "contracts", "files": list(checks.CONTRACT_TESTS)}),
        (
            [TEMPLATES_SWEEP],
            {"suite": "contracts", "files": [*checks.CONTRACT_TESTS, TEMPLATES_SWEEP]},
        ),
        (
            [ENV_SWEEP, TEMPLATES_SWEEP],
            {
                "suite": "contracts",
                "files": [*checks.CONTRACT_TESTS, ENV_SWEEP, TEMPLATES_SWEEP],
                "env": {"TICO_SWEEP_ALL": "1"},
            },
        ),
    ):
        monkeypatch.setattr(checks, "selection", lambda *a, sweeps=sweeps, **kw: {**picked, "sweeps": sweeps})
        assert checks.prepare("pull_request", "base", target)["matrix"]["include"] == [job], sweeps
    # run() hands the job's environment to pytest; an incremental release plan's `sweeps` do the same for its lane.
    for name in [*checks.CONTRACT_TESTS, ENV_SWEEP, TEMPLATES_SWEEP]:
        source(tmp_path, name, "")
    monkeypatch.setattr(checks, "ROOT", tmp_path)
    monkeypatch.delenv("TICO_SWEEP_ALL", raising=False)
    envs = []
    monkeypatch.setattr(
        checks.subprocess, "run", lambda command, **kw: envs.append(kw.get("env")) or SimpleNamespace(returncode=1)
    )
    assert checks.run(target, "contracts") == 1
    increment = tmp_path / "increment.json"
    for sweeps in ([ENV_SWEEP], []):
        files = [*checks.CONTRACT_TESTS, ENV_SWEEP]
        increment.write_text(json.dumps({"jobs": [{"name": "contracts", "files": files}], "sweeps": sweeps}))
        assert checks.run(increment, "contracts") == 1
    assert [(env or {}).get("TICO_SWEEP_ALL") for env in envs] == ["1", "1", None]


def test_docs_plan_has_an_explicit_no_test_job_and_never_calls_pytest(tmp_path, monkeypatch, mapped):
    # CHANGELOG.md and docs/openapi/v2.json are gone; pytest.ini is a tracked file a test reads.
    for read, reader in (("pytest.ini", "backend/tests/test_ddl_guard.py"),):
        both = checks.selection(["backend/task_engine.py", read])["python"]
        assert reader in both and "backend/tests/test_scheduler.py" in both, read
    monkeypatch.setattr(
        checks,
        "changed_files",
        lambda _, head="HEAD", only=None: [] if only else ["docs/images/removed.png", "README.md"],
    )
    fake_collection(monkeypatch, lambda: pytest.fail("docs must not collect tests"))
    target = tmp_path / "plan.json"
    plan = checks.prepare("pull_request", "base", target)
    assert plan["python"] == [] and not plan["caddy"]
    assert plan["matrix"]["include"] == [{"suite": "selection", "files": []}]
    monkeypatch.setattr(checks.subprocess, "run", lambda *a, **k: pytest.fail("must not run tests"))
    assert checks.run(target, "selection") == 0
    plan["python"] = None
    target.write_text(json.dumps(plan))
    with pytest.raises(RuntimeError, match="explicitly unaffected"):
        checks.run(target, "selection")
    assert checks.selection(["docs/example.md"], "push")["python"] is None


def source(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def smoke_tree(root):
    """A temporary tree reads its own copy of the smoke set (rules 2 to 4 run it)."""
    source(root, checks.SMOKE_FILE, (ROOT / checks.SMOKE_FILE).read_text())


def test_typescript_comments_do_not_run_the_python_modules_they_describe(tmp_path):
    source(tmp_path, "backend/health.py", "VALUE = 1\n")
    source(tmp_path, "web/src/page.ts", "export function openPage() {}\n")
    source(
        tmp_path,
        "web/src/page.test.ts",
        "// backend/health.py serves this shape.\n/* backend.health.VALUE */\nimport { openPage } from './page';\n"
        "const url = 'https://acme.example'; openPage(); // backend.health\n",
    )
    graph = checks.DependencyMap(tmp_path)
    assert graph.runs["web/src/page.test.ts"] == {"web/src/page.ts"}
    assert "https://acme.example" in checks.without_js_comments((tmp_path / "web/src/page.test.ts").read_text())


def test_command_names_and_table_sweeps_link_to_defining_modules(tmp_path):
    smoke_tree(tmp_path)
    source(
        tmp_path,
        "clients/commands/widgets.py",
        '@tool("tico_widget_add")\ndef add(): pass\nCLI = [Command("widget add", "add a widget")]\n',
    )
    source(tmp_path, "clients/commands/other.py", '@tool("tico_other_list")\ndef listing(): pass\n')
    source(tmp_path, "clients/tests/test_mcp_widget.py", 'def test_x(): assert tools["tico_widget_add"]\n')
    source(tmp_path, "clients/tests/test_cli_widget.py", 'def test_x(): run(["widget", "add", "--name", "sample"])\n')
    source(tmp_path, "clients/tests/test_tree.py", 'def test_x(): hubcli.parser()\n')
    source(tmp_path, "clients/tests/test_other.py", 'def test_x(): assert tools["tico_other_list"]\n')
    graph = checks.DependencyMap(tmp_path)
    tests = {"clients/tests/test_mcp_widget.py", "clients/tests/test_cli_widget.py", "clients/tests/test_tree.py"}
    assert graph.run_by["clients/commands/widgets.py"] == tests - {"clients/tests/test_tree.py"}
    assert graph.command_sweeps_for("clients/commands/widgets.py") == {"clients/tests/test_tree.py"}
    changed = ["clients/commands/widgets.py"]
    picked = checks.selection(changed, root=tmp_path, graph=graph)
    light = checks.narrow(picked, changed, "pull_request", root=tmp_path, graph=graph)
    assert tests <= set(light["python"])
    assert "clients/tests/test_other.py" not in light["python"]


def test_command_sweeps_do_not_change_hub_counts_or_propagate_from_dependencies(tmp_path):
    smoke_tree(tmp_path)
    source(tmp_path, "clients/dbquery.py", "def query(): pass\n")
    source(
        tmp_path,
        "clients/commands/strategy.py",
        'from clients.dbquery import query\n@tool("tico_growth_source_run")\ndef run(): query()\n',
    )
    test = "backend/tests/test_growth_db_query.py"
    source(tmp_path, test, "from clients.commands import strategy\ndef test_x(): strategy.run()\n")
    sweeps = {f"clients/tests/test_sweep{i}.py" for i in range(checks.HUB_TEST_USERS + 1)}
    for sweep in sweeps:
        source(tmp_path, sweep, 'def test_x(): hubcli.parser(); tools["tico_growth_source_run"]\n')
    graph = checks.DependencyMap(tmp_path)
    assert graph.run_by["clients/commands/strategy.py"] == {test}
    changed = ["clients/dbquery.py"]
    picked = checks.selection(changed, root=tmp_path, graph=graph)
    light = checks.narrow(picked, changed, "merge_group", root=tmp_path, graph=graph)
    assert test in light["python"] and light["narrow"]["tier"][test] == 5
    assert not sweeps & set(picked["python"])
    for module in ("clients/commands/strategy.py", "clients/commands/gone.py"):
        changed = [module]
        picked = checks.selection(changed, root=tmp_path, graph=graph)
        light = checks.narrow(picked, changed, "pull_request", root=tmp_path, graph=graph)
        assert sweeps <= set(light["python"])


def test_the_explicit_upgrade_checks_exist():
    assert all((ROOT / test).is_file() for test in checks.UPGRADE_TESTS)


def test_package_initialization_reaches_tests_through_one_helper_but_still_stops_at_hubs(tmp_path, monkeypatch):
    smoke_tree(tmp_path)
    source(tmp_path, "backend/sections/__init__.py", "from . import growth\n")
    source(tmp_path, "backend/sections/growth.py", "VALUE = 1\n")
    source(tmp_path, "backend/sections/finance.py", "VALUE = 2\n")
    source(tmp_path, "backend/tests/helpers/demo.py", "from backend.sections import finance\n")
    source(tmp_path, "backend/tests/test_demo.py", "from backend.tests.helpers import demo\ndef test_x(): pass\n")
    source(tmp_path, "backend/tests/test_direct.py", "from backend.sections import finance\ndef test_x(): pass\n")
    source(tmp_path, "backend/tests/test_other.py", "def test_x(): pass\n")
    graph = checks.DependencyMap(tmp_path)
    changed = ["backend/sections/growth.py"]
    picked = checks.selection(changed, root=tmp_path, graph=graph)
    light = checks.narrow(picked, changed, "pull_request", root=tmp_path, graph=graph)
    assert "backend/tests/test_demo.py" in light["python"]
    assert light["narrow"]["tier"]["backend/tests/test_demo.py"] == 6
    assert "backend/tests/test_other.py" not in light["python"]
    monkeypatch.setattr(checks, "HUB_TEST_USERS", 0)
    capped = checks.narrow(picked, changed, "pull_request", root=tmp_path, graph=graph)
    assert "backend/tests/test_demo.py" not in capped["python"]


def test_hub_change_selects_every_test_that_imports_it_transitively_and_no_other(tmp_path, mapped):
    # A hub imported through a shared helper (the way most tests reach backend.app through test_api) selects every
    # test that imports the helper, at module level, in a function or by importlib. A conftest fixture body that runs
    # it is not followed: its users get the smoke set instead (rule 2).
    source(tmp_path, "backend/__init__.py", "")
    source(tmp_path, "backend/hub.py", "VALUE = 1\n")
    source(tmp_path, "backend/app.py", "from . import hub\n")
    source(tmp_path, "backend/leaf.py", "LEAF = 1\n")
    source(
        tmp_path,
        "backend/tests/conftest.py",
        "import pytest\n@pytest.fixture\ndef app():\n    from backend import app\n    return app\n",
    )
    source(tmp_path, "backend/tests/test_api.py", "from backend.app import hub\ndef test_api(): pass\n")
    source(tmp_path, "backend/tests/test_uses_helper.py", "from .test_api import hub\ndef test_x(): pass\n")
    source(tmp_path, "backend/tests/test_late.py", "def test_x():\n    import backend.app\n")
    source(tmp_path, "backend/tests/test_dynamic.py", "import importlib\nimportlib.import_module('backend.app')\n")
    source(tmp_path, "backend/tests/test_fixture.py", "def test_x(app): pass\n")
    source(tmp_path, "backend/tests/test_leaf.py", "from backend.leaf import LEAF\ndef test_x(): pass\n")
    smoke_tree(tmp_path)
    smoke_tests = checks.smoke(tmp_path)
    hub = checks.selection(["backend/hub.py"], root=tmp_path)
    direct = {
        "backend/tests/test_api.py",
        "backend/tests/test_dynamic.py",
        "backend/tests/test_late.py",
        "backend/tests/test_uses_helper.py",
    }
    assert direct <= set(hub["python"]) and set(smoke_tests) <= set(hub["python"])
    assert "backend/tests/test_fixture.py" not in hub["python"]
    assert not hub["caddy"]
    assert hub["reason"].startswith("measured dependency map")
    assert checks.selection(["backend/leaf.py"], root=tmp_path)["python"] == ["backend/tests/test_leaf.py"]
    # A computed import may load anything, so the file that makes it runs whatever changes.
    source(tmp_path, "backend/tests/test_any.py", "import importlib\nimportlib.import_module(name)\n")
    assert "backend/tests/test_any.py" in checks.selection(["backend/leaf.py"], root=tmp_path)["python"]
    source(tmp_path, "backend/broken.py", "syntax error !\n")
    assert set(smoke_tests) <= set(checks.selection(["backend/broken.py"], root=tmp_path)["python"])
    # On this checkout: a test-only change runs that test and the few that import, read or list it (or every file,
    # like test_local_imports), not the suite; the scheduler's guard follows
    # task_engine; the shared helper reaches the Caddy container test through caddy_assets.
    # test_ddl_guard scans all of backend/ (it skips tests at run time, which the map cannot see), so it is the twentieth;
    # test_schema_every_table reads every table the source makes in the same way, so it is the twenty-first;
    # test_system_jobs_list scans all of backend/ for recorded job keys, so it is one more.
    # test_entities_visible_lint scans all of backend/ for reads of the Directory's tables, so it is one more.
    # Script tests that import pr_checks.py (release_train, release_increment, release_notes, release_workflow,
    # hosted_release_check, main_red) or name a script that runs it (check_conflicts' hook stub), and the three
    # baseline test modules the OWNED_DATA table names by path, run for any test file change too: about 36 files.
    # The bound leaves room for a few more such script tests, so adding one doesn't fail every queue group behind it;
    # it is still a small share of the suite's ~1,500 test files.
    alone = checks.selection(["backend/tests/test_task_engine.py"])["python"]
    assert "backend/tests/test_task_engine.py" in alone and len(alone) < 50
    loops = checks.selection(["backend/task_engine.py"])
    assert "backend/tests/test_scheduler.py" in loops["python"] and not loops["caddy"]
    assert checks.selection(["backend/caddy_assets.py"])["caddy"]


def test_the_map_holds_one_syntax_tree_at_a_time(tmp_path, monkeypatch):
    # Every tree held at once peaked near 2.3 GB on this checkout, which the allocator keeps: four workers that each
    # built the map ran a merge queue VM out of memory. Each tree is let go before the next file is parsed.
    for n in range(3):
        source(tmp_path, f"m{n}.py", "import os\nVALUE = 1\n")
    source(tmp_path, "broken.py", "syntax error !\n")
    parse, trees, held = checks.ast.parse, [], []

    def tracked(*args, **kwargs):
        held.append(sum(tree() is not None for tree in trees))  # trees still alive when the next parse starts
        tree = parse(*args, **kwargs)
        trees.append(weakref.ref(tree))
        return tree

    monkeypatch.setattr(checks.ast, "parse", tracked)
    graph = checks.DependencyMap(tmp_path)
    monkeypatch.undo()  # pytest parses source itself to report a failure
    assert max(held) <= 1, held  # at most the one the caller is about to replace
    assert len(trees) == 6 and graph.unparsed == {"broken.py"}  # each readable file twice: imports, then the scans


def test_a_dotted_name_in_typescript_is_a_variable_not_a_bare_python_module(tmp_path):
    # `run.closest` in a web file is a JavaScript variable. Read as `import run` (a sys.path module, since a script
    # imports run bare), it ran every run.py; #3335's e2e/website-tools/run.py (since renamed) reached the conftest, so
    # every web file selected the whole suite. A shell script naming `python -m run.main` still runs it.
    source(tmp_path, "e2e/website-tools/run.py", "def main(): pass\n")
    source(tmp_path, "e2e/website-tools/practice.py", "import run\nrun.main()\n")
    source(tmp_path, "web/src/page.ts", "const run = document.body;\nrun.closest('x');\n")
    source(tmp_path, "scripts/go.sh", "python -m run.main\n")
    graph = checks.DependencyMap(tmp_path)
    assert "run" in graph.bare
    assert "e2e/website-tools/run.py" not in graph.runs["web/src/page.ts"]
    assert "e2e/website-tools/run.py" in graph.runs["scripts/go.sh"]


def test_python_m_on_a_package_without_an_init_runs_its_main(tmp_path):
    # `python -m backend.demo` runs backend/demo/__main__.py (a folder with no __init__.py), which runs the demo moved
    # to backend/modules/demo/demo.py: the Docker entrypoint and a test that start the demo select the demo's tests.
    source(tmp_path, "backend/__init__.py", "")
    source(tmp_path, "backend/modules/__init__.py", "")
    source(tmp_path, "backend/modules/demo/__init__.py", "")
    source(tmp_path, "backend/modules/demo/demo.py", "def main(): pass\n")
    source(tmp_path, "backend/demo/__main__.py", "from backend.modules.demo import demo\ndemo.main()\n")
    source(tmp_path, "docker/entrypoint.sh", "#!/bin/sh\nexec python -m backend.demo --in-container\n")
    source(
        tmp_path,
        "backend/tests/test_start.py",
        "import subprocess, sys\ndef test_x():\n    subprocess.run([sys.executable, '-m', 'backend.demo', '--help'])\n",
    )
    graph = checks.DependencyMap(tmp_path)
    for path in ("docker/entrypoint.sh", "backend/tests/test_start.py"):
        assert "backend/demo/__main__.py" in graph.runs[path], path
    assert "backend/modules/demo/demo.py" in graph.runs["backend/demo/__main__.py"]


def test_docs_and_workflow_edits_run_the_tests_that_read_them_not_the_suite(tmp_path, mapped):
    # The manual reads docs/ and the app imports the manual: a page edit runs the tests that read docs/ and the tests of
    # the manual itself, not every test that imports the app. A deleted page still runs everything.
    source(tmp_path, "backend/__init__.py", "")
    source(
        tmp_path,
        "backend/manual.py",
        "from pathlib import Path\nDOCS = Path(__file__).resolve().parents[1] / 'docs'\n"
        "def pages(): return [p.read_text() for p in DOCS.glob('*.md')]\n",
    )
    source(tmp_path, "backend/app.py", "from . import manual\n")
    source(tmp_path, "backend/tests/test_api.py", "from backend import app\ndef test_x(): pass\n")
    source(tmp_path, "backend/tests/test_manual.py", "from backend import manual\ndef test_x(): manual.pages()\n")
    source(
        tmp_path,
        "backend/tests/test_api_guide.py",
        "from pathlib import Path\nROOT = Path(__file__).parents[2]\n"
        "def test_x(): (ROOT / 'docs' / 'api.md').read_text()\n",
    )
    source(
        tmp_path,
        "scripts/tests/test_release_workflow.py",
        "from pathlib import Path\nROOT = Path(__file__).parents[2]\n"
        "def test_x(): (ROOT / '.github' / 'workflows' / 'release.yml').read_text()\n",
    )
    for name in ("docs/api.md", "docs/other.md", ".github/workflows/release.yml", checks.PR_WORKFLOW):
        source(tmp_path, name, "text\n")

    def picked(*changed):
        return checks.selection(list(changed), root=tmp_path, added=[])["python"]

    assert picked("docs/other.md") == ["backend/tests/test_manual.py"]
    assert picked("docs/api.md") == ["backend/tests/test_api_guide.py", "backend/tests/test_manual.py"]
    # A top-level page that no test or script reads selects nothing, deleted or not.
    assert picked("CHANGELOG.md") == []
    assert picked(".github/workflows/release.yml") == ["scripts/tests/test_release_workflow.py"]
    # Code beside a page still reaches whatever imports it.
    assert "backend/tests/test_api.py" in picked("docs/other.md", "backend/manual.py")
    assert picked("docs/removed.md") == ["backend/tests/test_manual.py"]
    # The PR workflow runs what reads it and the Caddy job it alone defines.
    workflow = checks.selection([checks.PR_WORKFLOW], root=tmp_path, added=[])
    assert workflow["python"] == [] and workflow["caddy"]
    # A file that lists the repository reads every page.
    source(
        tmp_path,
        "scripts/tests/test_tracked.py",
        "import subprocess\ndef test_x(): subprocess.run(['git', 'ls-files'])\n",
    )
    assert "scripts/tests/test_tracked.py" in picked("docs/other.md")
    # On this checkout: a page edit runs the docs and manual tests, not the suite; release tests read the workflows;
    # the PR workflow and the selector run the selector's tests, not the suite.
    page = checks.selection(["docs/api.md"], added=[])["python"]
    assert {"backend/tests/test_docs.py", "backend/tests/test_manual.py"} <= set(page) and len(page) < 60
    assert "backend/tests/test_api.py" not in page
    assert checks.selection(["CHANGELOG.md"], added=[])["python"] == []
    assert "scripts/tests/test_release_workflow.py" in checks.selection([".github/workflows/release.yml"])["python"]
    for changed in (checks.PR_WORKFLOW, "scripts/pr_checks.py", "scripts/ci_install.sh"):
        plan = checks.selection([changed], added=[])
        assert "scripts/tests/test_pr_checks.py" in plan["python"] and len(plan["python"]) < 60, changed


def test_scripts_and_files_a_test_runs_or_reads_by_path_select_it(tmp_path):
    # Non-backend surfaces map to the tests that execute or read them: a script run by path, a module run with -m, a
    # shell script naming a Python module, a data file opened through a __file__-located folder.
    source(tmp_path, "scripts/build.py", "print(1)\n")
    source(tmp_path, "scripts/tool.sh", "#!/bin/sh\npython -m setup.cli \"$@\"\n")
    source(tmp_path, "setup/__init__.py", "")
    source(tmp_path, "setup/cli.py", "X = 1\n")
    source(tmp_path, "setup/data/plans.json", "{}\n")
    source(
        tmp_path,
        "setup/plans.py",
        "from pathlib import Path\nDATA = Path(__file__).parent / 'data'\n"
        "def load(): return (DATA / 'plans.json').read_text()\n",
    )
    source(
        tmp_path,
        "scripts/tests/test_build.py",
        "import subprocess, sys\ndef test_x(): subprocess.run([sys.executable, 'scripts/build.py'])\n",
    )
    source(
        tmp_path,
        "scripts/tests/test_tool.py",
        "import subprocess\ndef test_x(): subprocess.run(['sh', 'scripts/tool.sh'])\n",
    )
    source(tmp_path, "setup/tests/test_plans.py", "from setup import plans\ndef test_x(): plans.load()\n")
    build = checks.selection(["scripts/build.py"], root=tmp_path)
    assert build["python"] == ["scripts/tests/test_build.py"]
    assert checks.selection(["setup/cli.py"], root=tmp_path)["python"] == ["scripts/tests/test_tool.py"]
    assert checks.selection(["setup/data/plans.json"], root=tmp_path)["python"] == ["setup/tests/test_plans.py"]


def test_caddy_job_follows_the_image_inputs_and_a_selective_plan_runs_the_image_import_check(tmp_path, monkeypatch):
    source(tmp_path, "backend/__init__.py", "")
    source(tmp_path, "backend/caddy_assets.py", "from . import routes\n")
    source(tmp_path, "backend/routes.py", "")
    source(tmp_path, "backend/other.py", "")
    source(tmp_path, "docker/entrypoint.sh", "#!/bin/sh\n")
    for changed, caddy in (
        (["backend/routes.py"], True),
        (["backend/other.py"], False),
        (["docker/entrypoint.sh"], True),
    ):
        assert checks.selection(changed, root=tmp_path)["caddy"] is caddy, changed
    source(tmp_path, "Dockerfile", "RUN .venv/bin/python -c 'import backend.other' && true\n")
    calls = []
    monkeypatch.setattr(checks.subprocess, "run", lambda command, **kw: calls.append(command))
    checks.image_checks(["backend/other.py", "README.md"], tmp_path)
    assert calls == [[checks.sys.executable, "-c", "import backend.other"]]
    source(tmp_path, "backend/other.py", "syntax error !\n")
    with pytest.raises(SyntaxError):
        checks.image_checks(["backend/other.py"], tmp_path)
    source(tmp_path, "Dockerfile", "FROM scratch\n")
    with pytest.raises(RuntimeError, match="import check"):
        checks.image_checks([], tmp_path)


def test_a_listing_that_uses_only_names_sees_added_files_and_a_content_listing_sees_edits(tmp_path, mapped):
    source(tmp_path, "skills/a.md", "a\n")
    head = "from pathlib import Path\nSKILLS = Path(__file__).parents[1] / 'skills'\n"
    source(tmp_path, "tests/test_names.py", head + "def test_x(): assert [p.name for p in SKILLS.glob('*.md')]\n")
    source(
        tmp_path, "tests/test_bodies.py", head + "def test_x(): assert [p.read_text() for p in SKILLS.glob('*.md')]\n"
    )
    edited = checks.selection(["skills/a.md"], root=tmp_path, added=[])
    assert edited["python"] == ["tests/test_bodies.py"]
    added = checks.selection(["skills/a.md"], root=tmp_path, added=["skills/a.md"])
    assert added["python"] == ["tests/test_bodies.py", "tests/test_names.py"]
    # A read anywhere in the file (module level, another function) may read what was listed: edits reach it.
    source(
        tmp_path,
        "tests/test_module.py",
        head + "FILES = sorted(SKILLS.glob('*.md'))\nTEXT = [p.read_text() for p in FILES]\n",
    )
    source(
        tmp_path,
        "tests/test_split.py",
        head + "def names(): return list(SKILLS.iterdir())\ndef test_x(): assert [p.read_bytes() for p in names()]\n",
    )
    edited = checks.selection(["skills/a.md"], root=tmp_path, added=[])["python"]
    assert {"tests/test_module.py", "tests/test_split.py"} <= set(edited) and "tests/test_names.py" not in edited
    # On this checkout, edits (CI passes only --diff-filter=A files as added) reach the guards that list and read.
    frozen = checks.selection(["clients/tests/cli_fixtures/thread.json"], added=[])["python"]
    assert "backend/tests/test_bot_instruction_commands.py" in frozen


def test_groups_are_sized_to_the_job_target():
    # One VM holds WORKERS x (target - setup) seconds of one-worker test time, so it is never planned past the target;
    # never 0 VMs, never past the cap.
    per_python = checks.WORKERS * (checks.JOB_SECONDS - checks.SETUP_SECONDS["python"])
    assert checks.job_count(0, "python") == 1
    assert checks.job_count(per_python, "python") == 1 and checks.job_count(per_python + 1, "python") == 2
    assert checks.job_count(2 * per_python, "python") == 2
    assert checks.job_count(10**9, "python") == checks.MAX_JOBS
    # The recorded suite (Nov 9: about 25,800 one-worker seconds in 1,050 files) splits into VMs of about
    # TICO_CI_JOB_SECONDS each, setup included: 72 of them, under MAX_JOBS.
    suite = Counter({f"backend/tests/test_{i}.py": 1 for i in range(936)})
    split, loads = checks.groups(suite, {name: 25800 / 936 for name in suite})
    # Files are whole, so a VM can run one file past its target (a file's worth of about 30 s on each worker).
    assert len(split) == checks.job_count(25800, "python") == math.ceil(25800 / per_python) == 72
    assert max(loads) / checks.WORKERS + checks.SETUP_SECONDS["python"] <= checks.JOB_SECONDS + 30
    # A small selection still takes one VM.
    assert len(checks.groups(Counter({"a.py": 3}), {"a.py": 200})[0]) == 1
    # Files about the suite's average size (30 one-worker seconds) pack exactly: 30 of them fill three VMs.
    counts = Counter({f"t{i}.py": 1 for i in range(30)})
    split, loads = checks.groups(counts, {name: 30 for name in counts})
    assert len(split) == checks.job_count(900, "python") == 3
    assert max(loads) / checks.WORKERS + checks.SETUP_SECONDS["python"] <= checks.JOB_SECONDS
    assert sorted(sum(split, [])) == sorted(counts)


def test_a_pr_merge_ref_is_checked_against_current_main_not_the_older_event_base(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=t", "-c", "user.email=t@acme.example", *args], cwd=tmp_path, text=True
        ).strip()

    git("init", "-q", "-b", "main")
    (tmp_path / "start.py").write_text("x = 0\n")
    git("add", "-A")
    git("commit", "-qm", "Start")
    stale = git("rev-parse", "HEAD")
    git("checkout", "-qb", "feature")
    (tmp_path / "app.py").write_text("x = 1\n")
    git("add", "-A")
    git("commit", "-qm", "Product change")
    git("checkout", "-q", "main")
    (tmp_path / "other.py").write_text("y = 2\n")
    git("add", "-A")
    git("commit", "-qm", "Other change on main")
    main_tip = git("rev-parse", "HEAD")
    # GitHub checks out the PR merged into current main; the event's base sha is still the older tip.
    git("merge", "-q", "--no-edit", "feature")
    # changed_files, script_changes and selection bind ROOT at import, so they get this checkout as their root.
    # merge_parent gets it too; prepare and the diffs it runs are otherwise unchanged.
    monkeypatch.setattr(checks, "merge_parent", partial(checks.merge_parent, root=tmp_path))
    monkeypatch.setattr(checks, "changed_files", partial(checks.changed_files, root=tmp_path))
    monkeypatch.setattr(checks, "script_changes", partial(checks.script_changes, root=tmp_path))
    monkeypatch.setattr(checks, "selection", partial(checks.selection, root=tmp_path))
    # image_checks needs the Dockerfile of a real checkout; this temporary repo has none.
    monkeypatch.setattr(checks, "image_checks", lambda changed, root=None: None)
    fake_collection(monkeypatch, lambda: Counter({"scripts/tests/test_pr_checks.py": 1}))
    assert checks.merge_parent(stale) == main_tip
    plan = checks.prepare("pull_request", stale, tmp_path / "plan.json")
    assert plan["changed"] == ["app.py"]


def receipt_job(name, url, status="completed", conclusion="success"):
    return {
        "name": name,
        "html_url": url,
        "status": status,
        "conclusion": conclusion,
        "started_at": "2026-11-04T17:00:00Z",
        "completed_at": "2026-11-04T17:01:30Z",
    }


def run_receipt(stdin):
    """The receipt action as the timings job runs it: gh's output on stdin, the summary and exit code back."""
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "pr_checks.py"), "receipt"],
        input=stdin,
        capture_output=True,
        timeout=60,
    )
    return result.returncode, result.stdout.decode()


JOBS = [
    receipt_job("tests (1)", "https://github.com/ticoteam/tico/actions/runs/1/job/11"),
    receipt_job("static", "https://github.com/ticoteam/tico/actions/runs/1/job/12", conclusion="failure"),
]
ERROR_PAGE = {"message": "Server Error", "documentation_url": "https://docs.github.com/rest"}


def test_a_receipt_of_jobs_pages_is_the_table_without_a_note():
    code, out = run_receipt(json.dumps([{"total_count": 2, "jobs": JOBS}]).encode())
    assert code == 0
    assert out == checks.receipt(JOBS) + "\n" and checks.RECEIPT_INCOMPLETE not in out


def test_an_error_page_beside_a_jobs_page_keeps_the_jobs_and_says_the_receipt_is_incomplete():
    code, out = run_receipt(json.dumps([ERROR_PAGE, {"total_count": 2, "jobs": JOBS}]).encode())
    assert code == 0
    assert "| [tests (1)](https://github.com/ticoteam/tico/actions/runs/1/job/11) | success | 90.0 |" in out
    assert "| [static](https://github.com/ticoteam/tico/actions/runs/1/job/12) | failure | 90.0 |" in out
    assert "Server Error" not in out and out.rstrip().endswith(checks.RECEIPT_INCOMPLETE)


@pytest.mark.parametrize(
    "stdin",
    [
        json.dumps([ERROR_PAGE]).encode(),  # an error-only response
        b'[{"total_count": 2, "jobs": [',  # invalid JSON
        b"\xff",  # not UTF-8
        json.dumps(ERROR_PAGE).encode(),  # a top level that is not a list
        json.dumps([{"jobs": "not a list"}]).encode(),  # jobs that are not a list
        json.dumps([{"jobs": [{"name": "half"}]}]).encode(),  # a job without its fields
    ],
)
def test_a_receipt_that_cannot_read_its_pages_exits_zero_and_says_so(stdin):
    code, out = run_receipt(stdin)
    assert code == 0
    assert out.startswith("| Job | Result | Seconds |") and out.rstrip().endswith(checks.RECEIPT_INCOMPLETE)


def test_the_main_cache_warm_up_saves_the_keys_pr_checks_restore():
    """Without main pushes, pr-cache.yml keeps main's caches fresh. Each cache it warms is a PR-check cache with the
    same action, key, path or shared key, on the same GitHub-hosted runner image (a key holds the image and arch), and every
    cache it fills itself is looked up first, so a warm day downloads nothing."""
    import yaml

    pr = yaml.safe_load((ROOT / ".github" / "workflows" / "pr-checks.yml").read_text())
    warm = yaml.safe_load((ROOT / ".github" / "workflows" / "pr-cache.yml").read_text())

    def caches(doc):
        for name, job in doc["jobs"].items():
            if doc is warm and name == "sqlite":
                continue  # restored inside .github/actions/sqlite, on both CPUs (test_image_pins.py checks it)
            for step in job.get("steps", []):
                uses, args = step.get("uses", ""), dict(step.get("with") or {})
                # A restore-only step (actions/cache/restore, same pinned commit) restores what actions/cache saves.
                uses = uses.replace("actions/cache/restore@", "actions/cache@")
                if "actions/cache@" in uses or "rust-cache@" in uses or args.get("cache"):
                    lookup = args.pop("lookup-only", None)
                    yield args.get("key") or args.get("shared-key") or args["cache"], uses, args, job["runs-on"], lookup

    restored = list(caches(pr))
    warmed = list(caches(warm))
    venv = (
        "venv-ubuntu24-${{ runner.arch }}-py${{ steps.python.outputs.python-version }}-"
        "${{ hashFiles('backend/requirements-dev.txt', 'scripts/ci_install.sh') }}"
    )
    assert (
        {w[0] for w in warmed}
        == {r[0] for r in restored}
        == {
            "pip",
            "npm",
            venv,
            "pr-rust-lint",
            "pr-conformance",
            "pinned-tools-${{ runner.os }}-${{ runner.arch }}-${{ hashFiles('scripts/pinned_tool.sh') }}",
            "everystate-${{ runner.os }}-${{ runner.arch }}-${{ hashFiles('scripts/check_formal.py') }}",
        }
    )
    # The venv key names the exact Python its job set up: each job restoring or saving it sets Python up first, as
    # `python`, and only PR checks' restore-only action reads it there (a pull request or queue group saves nothing).
    # Every reader, not just one, has the warmer's exact path and key, or it would never hit.
    venv_with = {"path": "${{ runner.temp }}/venv", "key": venv}
    for doc, action, expected in (
        (pr, "actions/cache/restore@", venv_with),
        (warm, "actions/cache@", {**venv_with, "lookup-only": True}),
    ):
        for name, job in doc["jobs"].items():
            steps = job.get("steps", [])
            at = [i for i, step in enumerate(steps) if "venv" in str((step.get("with") or {}).get("key", ""))]
            if not at:
                continue
            assert len(at) == 1 and action in steps[at[0]]["uses"], name
            assert steps[at[0]]["with"] == expected, name
            setup = [i for i, step in enumerate(steps) if "actions/setup-python@" in step.get("uses", "")]
            assert len(setup) == 1 and steps[setup[0]].get("id") == "python" and setup[0] < at[0], name
            install = [i for i, step in enumerate(steps) if "scripts/ci_install.sh" in str(step.get("run", ""))]
            assert install and at[0] < install[0], name
    # plan, collection, tests, static, web-build, web-lint, formal, merge, caddy-linux
    assert sum(venv in str(job) for job in pr["jobs"].values()) == 9
    for ident, uses, args, runner, lookup in warmed:
        assert runner in ("ubuntu-24.04", "macos-latest"), ident
        assert any((uses, args) == (r[1], r[2]) and runner == r[3] for r in restored), ident
        assert lookup is True or ident in ("pip", "npm"), ident  # setup-python/node have no lookup-only
    assert "schedule" in warm[True] and warm[True]["push"]["branches"] == ["main"]
    assert set(pr[True]) == {"pull_request", "merge_group"}
    assert "converted_to_draft" not in pr[True]["pull_request"]["types"]


def test_the_receipt_step_is_cosmetic_and_nothing_waits_on_the_timings_job():
    job = workflow_jobs()["jobs"]["timings"]
    steps = {step.get("name"): step for step in job["steps"]}
    receipt_step = steps["Per-job timings linked from the PR check"]
    assert receipt_step["continue-on-error"] is True
    assert receipt_step["timeout-minutes"] * 2 <= job["timeout-minutes"]
    assert "timings" not in workflow_jobs()["jobs"]["checks"]["needs"]


def workflow_jobs():
    import yaml

    return yaml.safe_load((ROOT / ".github" / "workflows" / "pr-checks.yml").read_text())


def test_a_merge_group_diffs_its_queue_base_to_its_queue_head_not_the_checkout(tmp_path):
    """GitHub merges a queue group into its base, and that merge commit is the change under test: the diff is base to
    the group's head, whatever the checkout (HEAD) happens to be."""

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=t", "-c", "user.email=t@acme.example", *args], cwd=tmp_path, text=True
        ).strip()

    git("init", "-q", "-b", "main")
    (tmp_path / "app.py").write_text("x = 1\n")
    git("add", "-A")
    git("commit", "-qm", "Start")
    base = git("rev-parse", "HEAD")
    git("checkout", "-qb", "feature")
    (tmp_path / "app.py").write_text("x = 2\n")
    (tmp_path / "new.py").write_text("y = 1\n")
    git("add", "-A")
    git("commit", "-qm", "Change")
    git("checkout", "-q", "main")
    git("merge", "-q", "--no-ff", "--no-edit", "feature")
    queue_head = git("rev-parse", "HEAD")
    git("checkout", "-q", base)  # the checkout is the old base; the group's head is the merge commit
    assert sorted(checks.changed_files(base, queue_head, root=tmp_path)) == ["app.py", "new.py"]
    assert checks.changed_files(base, queue_head, root=tmp_path, only="A") == ["new.py"]
    assert checks.changed_files(base, root=tmp_path) == []


def test_a_queue_group_diffs_the_same_files_its_pull_request_run_did_plus_the_changes_queued_ahead(tmp_path, mapped):
    """PR checks == queue checks. A pull request run diffs its merge commit from main as it was then (merge_parent, even
    when the event's base sha is stale); its queue group diffs the group's head from the group's base. For the same
    change the two lists match, and a group behind another holds the union, so the queue never selects less."""

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=t", "-c", "user.email=t@acme.example", *args], cwd=tmp_path, text=True
        ).strip()

    def commit(name, text, message):
        (tmp_path / name).write_text(text)
        git("add", "-A")
        git("commit", "-qm", message)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    stale = commit("app.py", "x = 1\n", "Start")
    git("checkout", "-qb", "one")
    commit("one.py", "a = 1\n", "One")
    git("checkout", "-qb", "two", "main")
    commit("two.py", "b = 1\n", "Two")
    git("checkout", "-q", "main")
    base = commit("other.py", "c = 1\n", "Main moves on")
    # GitHub's refs/pull/N/merge: the branch merged into main as main is when the run starts.
    git("checkout", "-q", "--detach", base)
    git("merge", "-q", "--no-ff", "--no-edit", "two")
    pr_merge = git("rev-parse", "HEAD")
    pr_base = checks.merge_parent(stale, pr_merge, root=tmp_path)
    assert pr_base == base
    pr_files = checks.changed_files(pr_base, pr_merge, root=tmp_path)
    # Alone in its group: the group's head is the same merge onto the same base.
    git("checkout", "-q", "--detach", base)
    git("merge", "-q", "--no-ff", "--no-edit", "two")
    alone = git("rev-parse", "HEAD")
    assert checks.changed_files(base, alone, root=tmp_path) == pr_files == ["two.py"]
    # Behind `one` in a group: its head carries both changes, so it selects at least what its pull request run did.
    git("checkout", "-q", "--detach", base)
    git("merge", "-q", "--no-ff", "--no-edit", "one")
    git("merge", "-q", "--no-ff", "--no-edit", "two")
    behind = git("rev-parse", "HEAD")
    assert checks.changed_files(base, behind, root=tmp_path) == ["one.py", "two.py"]
    for files in (["backend/task_engine.py"], ["conftest.py"], ["web/src/main.tsx"], [checks.PR_WORKFLOW]):
        pr, queue = checks.selection(files, "pull_request"), checks.selection(files, "merge_group")
        assert pr == queue, files


def test_a_merge_group_plans_its_own_selection_and_never_runs_the_pull_request_gates(tmp_path, monkeypatch, mapped):
    files = {"backend/tests/test_task_engine.py": 2, "backend/tests/test_auth.py": 10}
    fake_collection(monkeypatch, lambda: Counter(files))

    def refuse(*args, **kwargs):
        raise AssertionError("a merge queue group is checked from its own base, not from a pull request's merge parent")

    monkeypatch.setattr(checks, "merge_parent", refuse)
    monkeypatch.setattr(checks, "image_checks", lambda changed: None)
    seen = []

    def fake_changed(base, head="HEAD", only=None):
        seen.append((base, head, only))
        return [] if only else ["backend/task_engine.py"]

    monkeypatch.setattr(checks, "changed_files", fake_changed)
    target = tmp_path / "plan.json"
    plan = checks.prepare("merge_group", "queue-base", target, head="queue-head")
    assert seen == [("queue-base", "queue-head", None), ("queue-base", "queue-head", "A")]
    assert plan["reason"].startswith("measured dependency map") and plan["python"] is not None
    expected = sorted(set(checks.selection(["backend/task_engine.py"])["python"]) & set(files))
    assert plan["python"] == expected
    # An empty group diff falls back to the full suite, as a pull request's does.
    monkeypatch.setattr(checks, "changed_files", lambda base, head="HEAD", only=None: [])
    assert checks.prepare("merge_group", "queue-base", target, head="queue-head")["python"] == [
        "backend/tests/test_auth.py"
    ]


def test_every_job_runs_on_a_github_hosted_runner_and_only_a_ready_pull_request_runs_its_tests():
    doc = workflow_jobs()
    assert doc[True]["merge_group"] == {"types": ["checks_requested"]}
    assert doc[True]["pull_request"]["types"] == ["opened", "synchronize", "reopened", "ready_for_review"]
    assert doc["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"
    assert "github.ref" in doc["concurrency"]["group"]
    jobs = doc["jobs"]
    # PR checks and the merge queue take no RunsOn label and no repository variable: every job is GitHub-hosted.
    expected = {name: "ubuntu-24.04" for name in jobs}
    expected |= {
        "caddy-linux": "${{ matrix.arch == 'arm64' && 'ubuntu-24.04-arm' || 'ubuntu-24.04' }}",
    }
    assert {name: job["runs-on"] for name, job in jobs.items()} == expected
    # PR checks == queue checks: every job the gate needs runs on a ready pull request from this repository as well as
    # in a queue group, under the same condition, so a failure shows on the pull request before it is enqueued.
    ready = (
        "github.event_name == 'merge_group' || (github.event_name == 'pull_request' && "
        "!github.event.pull_request.draft && github.event.pull_request.head.repo.full_name == github.repository)"
    )
    gated = ("web-build", "web-lint", "web-tests", "formal", "rust-lint", "caddy-linux", "advisories", "desktop")
    for name in ("tests", *gated):
        assert ready in jobs[name]["if"], name
    # Every job but the tests starts a VM only when the plan sees a change it reads.
    for name, output in (
        ("web-build", "web"),
        ("web-lint", "web"),
        ("formal", "formal"),
        ("rust-lint", "rust_lint"),
        ("advisories", "advisories"),
        ("desktop", "desktop"),
        ("caddy-linux", "caddy"),
    ):
        assert f"needs.plan.outputs.{output} == 'true'" in jobs[name]["if"], name
    assert "needs.plan.outputs.web_tests != 'none'" in jobs["web-tests"]["if"]
    assert all(jobs[name]["needs"] == "plan" for name in gated)
    for output in ("web", "web_tests", "web_shards", "formal"):
        assert jobs["plan"]["outputs"][output] == f"${{{{ steps.plan.outputs.{output} }}}}"
    # Only the cosmetic timing receipt (nothing waits on it) and the merge commit checks (a pull request's own static
    # checks job runs the same list on its head) run in the merge queue alone.
    for name in ("timings", "merge-checks", "release-owner"):
        assert "github.event_name == 'merge_group'" in jobs[name]["if"], name
        assert "github.event_name == 'pull_request'" not in jobs[name]["if"], name
    queue_only = {name for name, job in jobs.items() if "pull_request" not in str(job.get("if", "pull_request"))}
    assert queue_only == {"timings", "merge-checks", "release-owner"}
    assert set(jobs) == {
        "plan",
        "collection",
        "static",
        "web-build",
        "web-lint",
        "web-tests",
        "formal",
        "merge-checks",
        "tests",
        "checks",
        "rust-lint",
        "caddy-linux",
        "advisories",
        "desktop",
        "timings",
        "release-owner",
    }


def test_a_draft_starts_no_job_and_marking_it_ready_or_pushing_to_a_ready_pull_request_runs_the_checks():
    """Builders push a draft freely: no job runs on it. Marking it ready runs the pull request jobs, and so does each
    later push while it stays ready. `checks` is skipped on a draft, and GitHub never enqueues a draft."""
    import yaml

    doc = workflow_jobs()
    assert {"ready_for_review", "synchronize", "opened", "reopened"} <= set(doc[True]["pull_request"]["types"])
    for name, job in doc["jobs"].items():
        condition = str(job.get("if", ""))
        queue_only = "github.event_name == 'merge_group'" in condition and "pull_request" not in condition
        assert queue_only or "!github.event.pull_request.draft" in condition, name
    # On a ready pull request nothing but the draft flag holds back the plan, the static checks and the gate. The static
    # checks run on pull requests only: the merge queue runs them in its merge commit checks job.
    assert doc["jobs"]["plan"]["if"] == "${{ !github.event.pull_request.draft }}"
    assert (
        doc["jobs"]["static"]["if"] == "${{ github.event_name == 'pull_request' && !github.event.pull_request.draft }}"
    )
    assert doc["jobs"]["checks"]["if"] == "${{ always() && !github.event.pull_request.draft }}"
    # Every other workflow that runs on a pull request holds its jobs back on a draft too (a push to main still runs).
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        other = yaml.safe_load(path.read_text())
        triggers = other.get(True) or other.get("on") or {}
        if path.name == "pr-checks.yml" or "pull_request" not in triggers:
            continue
        assert "ready_for_review" in triggers["pull_request"].get("types", []), path.name
        for name, job in other["jobs"].items():
            condition = str(job.get("if", ""))
            assert "!github.event.pull_request.draft" in condition, f"{path.name}:{name}"


def test_a_failed_suite_leg_cancels_its_queue_group_run_and_checks_still_reports():
    """A queue group stops at its first failed leg, so the queue drops it at once. A pull request's legs all finish:
    one run reports every failing leg, rather than one failure per push."""
    jobs = workflow_jobs()["jobs"]
    job = jobs["tests"]
    assert job["permissions"] == {"contents": "read", "actions": "write"}
    cancel = job["steps"][-1]
    # It names what failed first (every leg then ends "cancelled"), and the cancel is its last line.
    lines = cancel["run"].strip().splitlines()
    assert cancel["if"] == "failure() && github.event_name == 'merge_group'"
    assert lines[-1] == 'gh run cancel "$GITHUB_RUN_ID"'
    assert any(line.startswith('echo "::error title=') for line in lines)
    env = {k: v for k, v in cancel["env"].items() if k != "SUITE"}
    assert env == {"GH_TOKEN": "${{ github.token }}", "GH_REPO": "${{ github.repository }}"}
    # Only the tests leg and the plan (which cancels superseded queue groups) may write; every other job keeps a
    # read-only token (desktop narrows further to contents: read).
    write_jobs = {name for name, job in jobs.items() if "write" in str(job.get("permissions", ""))}
    assert write_jobs == {"tests", "plan"}
    assert jobs["desktop"]["permissions"] == {"contents": "read"}
    # The required gate still runs after a cancel, and a cancelled timing receipt never waits for a runner.
    assert "always()" in jobs["checks"]["if"] and "tests" in jobs["checks"]["needs"]
    assert "!cancelled()" in jobs["timings"]["if"]


def test_every_linux_job_runs_on_github_first_and_on_our_own_machines_only_behind_the_switch():
    """The repository is public, so GitHub-hosted runners are free and come first. A RunsOn label is only what
    TICO_CI_HOSTED=false, or a remote run that needs 8 vCPUs, falls back to; a job a pull request starts never uses one."""
    import yaml

    switched = set()
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        workflow = yaml.safe_load(path.read_text())
        events = workflow.get("on", workflow.get(True))  # YAML 1.1 reads a bare `on` key as true
        events = set([events] if isinstance(events, str) else events)
        for job_name, job in workflow["jobs"].items():
            runner = str(job.get("runs-on", ""))
            where = (path.name, job_name)
            if "runs-on=" not in runner:
                continue
            switched.add(path.name)
            before, _, own = runner.partition(" || format('runs-on={0}/")
            assert own, where
            # Then Tico's own CI pool, and RunsOn only while the pool is off. The pool takes these files on main only.
            choice, _, pool = before.partition(" || vars.TICO_CI_POOL == 'true' && ")
            assert "'tico-public-" in pool and events == {"workflow_dispatch"}, where
            assert path.name == "remote-run.yml" or pool.startswith("github.ref == 'refs/heads/main' && "), where
            assert choice.startswith(
                (
                    "${{ vars.TICO_CI_HOSTED != 'false' && ",
                    "${{ (vars.TICO_CI_HOSTED != 'false' ",
                    "${{ needs.candidate.outputs.github_full != 'true' && (vars.TICO_CI_HOSTED != 'false' ",
                )
            ), where
            assert "'ubuntu-24.04'" in choice and ("arm64" not in own or "'ubuntu-24.04-arm'" in choice), where
            for step in job.get("steps", []):
                if "/opt/ghc" in str(step.get("run", "")):
                    assert step.get("if") == "runner.environment == 'github-hosted'", where
    assert switched == {"ci.yml", "main-red.yml", "remote-run.yml"}
    remote = yaml.safe_load((ROOT / ".github/workflows/remote-run.yml").read_text())["jobs"]["run"]["runs-on"]
    assert remote.startswith("${{ (vars.TICO_CI_HOSTED != 'false' && inputs.cpus == '4') && 'ubuntu-24.04' || ")
    pool = "|| vars.TICO_CI_POOL == 'true' && format('tico-public-{0}cpu-x64', inputs.cpus) || format('runs-on="
    assert pool in remote


def test_checks_is_the_one_gate_and_fails_on_a_failed_or_cancelled_need_while_skipped_passes(tmp_path):
    gate = workflow_jobs()["jobs"]["checks"]
    assert gate["name"] == "checks" and "always()" in gate["if"]
    needs = set(gate["needs"])
    assert needs == set(workflow_jobs()["jobs"]) - {"checks", "timings", "release-owner"}  # the last two follow it
    env = gate["steps"][0]["env"]
    names = {
        key: found.group(1) for key, value in env.items() if (found := re.search(r"needs\.([\w-]+)\.result", value))
    }
    assert set(names.values()) == needs
    # A cancelled need makes the gate ask the run's jobs which step failed; a stub gh answers for the API.
    (tmp_path / "gh").write_text("#!/bin/sh\necho 'python-6: Run selected tests'\n")
    (tmp_path / "gh").chmod(0o755)

    def gate_run(results, **extra_env):
        run_env = {
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            **{key: results[name] for key, name in names.items()},
            **extra_env,
        }
        return subprocess.run(
            ["bash", "-e", "-c", gate["steps"][0]["run"]], env=run_env, capture_output=True, text=True
        )

    def exit_code(results, **extra_env):
        return gate_run(results, **extra_env).returncode

    passing = dict.fromkeys(needs, "success")
    assert exit_code(passing) == 0
    assert exit_code({**passing, "tests": "skipped", "caddy-linux": "skipped"}) == 0
    assert exit_code({**passing, "tests": "failure"}) == 1
    assert exit_code({**passing, "caddy-linux": "cancelled"}) == 1
    assert exit_code({**passing, "plan": "skipped"}) == 0
    # When the plan selected a job, its skip fails checks on same-repo runs (cannot skip green), while a fork PR still
    # skips it. A plan that selected none skips it green.
    assert env["NEED_DESKTOP"] == "${{ needs.plan.outputs.desktop }}"
    assert env["NEED_FORMAL"] == "${{ needs.plan.outputs.formal }}"
    assert env["NEED_WEB"] == "${{ needs.plan.outputs.web }}"
    assert (
        env["NEED_WEB_TESTS"] == "${{ needs.plan.outputs.web_tests != '' && needs.plan.outputs.web_tests != 'none' }}"
    )
    for job, need in (
        ("desktop", "NEED_DESKTOP"),
        ("formal", "NEED_FORMAL"),
        ("web-build", "NEED_WEB"),
        ("web-lint", "NEED_WEB"),
        ("web-tests", "NEED_WEB_TESTS"),
    ):
        assert exit_code({**passing, job: "skipped"}, **{need: "false"}) == 0, job
        assert exit_code({**passing, job: "skipped"}, **{need: "true", "SAME_REPO": "true"}) == 1, job
        assert exit_code({**passing, job: "success"}, **{need: "true", "SAME_REPO": "true"}) == 0, job
        assert exit_code({**passing, job: "failure"}, **{need: "false"}) == 1, job
        assert exit_code({**passing, job: "skipped"}, **{need: "true", "SAME_REPO": "false"}) == 0, job
        assert job in workflow_jobs()["jobs"]["timings"]["needs"], job
    cancelled = gate_run({**passing, "tests": "cancelled"})
    assert cancelled.returncode == 1 and "::error::Failed: python-6: Run selected tests." in cancelled.stdout


def test_a_deleted_file_runs_the_tests_that_name_or_read_its_old_path(tmp_path, mapped):
    smoke_tree(tmp_path)
    source(tmp_path, "backend/__init__.py", "")
    source(tmp_path, "backend/tests/test_missing_user.py", "from backend.missing import X\ndef test_x(): pass\n")
    source(
        tmp_path,
        "backend/tests/test_reads_path.py",
        "from pathlib import Path\ndef test_x(): Path('backend/missing.py').read_text()\n",
    )
    source(tmp_path, "backend/tests/test_unrelated.py", "def test_x(): pass\n")
    plan = checks.selection(["backend/missing.py"], root=tmp_path)
    assert plan["python"] == ["backend/tests/test_missing_user.py", "backend/tests/test_reads_path.py"]
    # Code that still names the old path would fail on import: its checks run with the smoke set.
    source(tmp_path, "backend/other.py", "from backend.missing import X\n")
    plan = checks.selection(["backend/missing.py"], root=tmp_path)
    assert "backend/tests/test_missing_user.py" in plan["python"]
    assert "backend/tests/test_unrelated.py" not in plan["python"]
    assert set(checks.smoke(tmp_path)) <= set(plan["python"])


def test_a_renamed_away_file_names_its_old_path_and_its_new_one(tmp_path):
    assert checks.name_status("R100\0web/src/a.js\0web/src/a.ts\0") == [("R", "web/src/a.ts", "web/src/a.js", 100)]

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=t", "-c", "user.email=t@acme.example", *args], cwd=tmp_path, text=True
        ).strip()

    git("init", "-q", "-b", "main")
    same = "export const value = 1;\n" * 40
    source(tmp_path, "web/src/a.js", same)
    source(tmp_path, "web/src/b.js", same)
    git("add", "-A")
    git("commit", "-qm", "Start")
    base = git("rev-parse", "HEAD")
    git("mv", "web/src/a.js", "web/src/a.ts")
    git("mv", "web/src/b.js", "web/src/c.js")
    source(tmp_path, "web/src/c.js", same + "// edited\n")
    git("add", "-A")
    git("commit", "-qm", "Rename")
    head = git("rev-parse", "HEAD")
    # A rename, with or without an edit, lists the old name (gone, rule 1) and the new one; only the new one is added.
    changed = ["web/src/a.js", "web/src/a.ts", "web/src/b.js", "web/src/c.js"]
    assert checks.changed_files(base, head, root=tmp_path) == changed
    assert checks.changed_files(base, head, root=tmp_path, only="A") == ["web/src/a.ts", "web/src/c.js"]


def test_a_pinned_file_runs_the_tests_that_read_it_and_the_smoke_set(tmp_path, mapped):
    smoke_tree(tmp_path)
    source(tmp_path, "requirements.txt", "flask==3.0.0\n")
    source(
        tmp_path,
        "backend/tests/test_deps.py",
        "from pathlib import Path\ndef test_x(): Path('requirements.txt').read_text()\n",
    )
    source(tmp_path, "backend/tests/test_unrelated.py", "def test_x(): pass\n")
    smoke_tests = checks.smoke(tmp_path)
    plan = checks.selection(["requirements.txt"], root=tmp_path)
    assert "backend/tests/test_deps.py" in plan["python"] and "backend/tests/test_unrelated.py" not in plan["python"]
    assert set(smoke_tests) <= set(plan["python"])
    assert checks.pinned("requirements-dev.txt") and checks.pinned("pytest.ini")
    assert not checks.pinned("docs/requirements.md")


def test_a_conftest_runs_the_tests_below_it_when_few_and_the_smoke_set_when_many(tmp_path, mapped):
    smoke_tree(tmp_path)
    smoke_tests = checks.smoke(tmp_path)
    source(tmp_path, "scripts/tests/conftest.py", "import pytest\n")
    source(tmp_path, "scripts/tests/test_small.py", "def test_x(): pass\n")
    small = checks.selection(["scripts/tests/conftest.py"], root=tmp_path)
    assert "scripts/tests/test_small.py" in small["python"] and not set(smoke_tests) & set(small["python"])
    for index in range(checks.CONFTEST_BELOW_LIMIT + 1):
        source(tmp_path, f"scripts/tests/test_many_{index}.py", "def test_x(): pass\n")
    big = checks.selection(["scripts/tests/conftest.py"], root=tmp_path)
    assert set(smoke_tests) <= set(big["python"])
    assert "scripts/tests/test_small.py" not in big["python"]


def test_an_unparsed_file_runs_the_checks_that_name_it_else_the_smoke_set(tmp_path, mapped):
    smoke_tree(tmp_path)
    smoke_tests = checks.smoke(tmp_path)
    source(tmp_path, "backend/broken.py", "syntax error !\n")
    source(tmp_path, "backend/tests/test_names_broken.py", "PATH = 'backend/broken.py'\ndef test_x(): pass\n")
    source(tmp_path, "backend/tests/test_other.py", "def test_x(): pass\n")
    named = checks.selection(["backend/broken.py"], root=tmp_path)
    assert named["python"] == ["backend/tests/test_names_broken.py"]
    source(tmp_path, "backend/broken2.py", "syntax error !\n")
    unnamed = checks.selection(["backend/broken2.py"], root=tmp_path)
    assert set(smoke_tests) <= set(unnamed["python"])


def test_index_html_script_urls_map_to_the_files_beside_the_page():
    # A path from the root (/src/main.tsx) or a relative one names a file in the page's folder; another site's does not.
    diff = (
        '+<script type="module" src="/src/main.tsx"></script>\n'
        '+<script src="https://cdn.example/x.js"></script>\n'
        "+++ web/index.html\n"
    )
    assert checks.script_srcs("web/index.html", diff) == ["web/src/main.tsx"]


def test_plan_refuses_to_run_outside_ci(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("TICO_PLAN_LOCAL", raising=False)
    monkeypatch.setattr(checks, "prepare", lambda *a: pytest.fail("plan collected tests outside CI"))
    monkeypatch.setattr(sys, "argv", ["pr_checks.py", "plan", "--event", "pull_request"])
    assert checks.main() == 2
    assert "runs in CI only" in capsys.readouterr().err


def test_an_index_html_script_rename_counts_as_a_change_to_the_file_it_loads(tmp_path):
    diff = '+<script src="app/b.js"></script>\n-<script src="app/a.js"></script>\n+++ web/index.html\n'
    assert checks.script_srcs("web/index.html", diff) == ["web/app/b.js"]

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=t", "-c", "user.email=t@acme.example", *args], cwd=tmp_path, text=True
        ).strip()

    git("init", "-q", "-b", "main")
    source(tmp_path, "web/index.html", '<script src="app/a.js"></script>\n')
    source(tmp_path, "web/app/a.js", "a\n")
    source(tmp_path, "web/app/b.js", "b\n")
    git("add", "-A")
    git("commit", "-qm", "Start")
    base = git("rev-parse", "HEAD")
    source(tmp_path, "web/index.html", '<script src="app/b.js"></script>\n')
    git("add", "-A")
    git("commit", "-qm", "Load b")
    head = git("rev-parse", "HEAD")
    assert checks.script_changes(base, head, ["web/index.html"], root=tmp_path) == ["web/app/b.js"]
    assert checks.script_changes(base, head, ["web/app/b.js"], root=tmp_path) == []


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
def test_pull_requests_and_queue_groups_never_run_the_full_suite(event, mapped):
    changes = (
        ["backend/task_engine.py"],
        ["conftest.py"],
        ["requirements.txt"],
        ["pytest.ini"],
        ["package-lock.json"],
        ["web/src/main.tsx"],
        ["web/src/gone.ts"],
        ["backend/missing.py"],
        ["docs/missing.md"],
        ["backend/tests/conftest.py"],
        ["Dockerfile"],
        [checks.PR_WORKFLOW],
        [],
    )
    for changed in changes:
        plan = checks.selection(changed, event)
        assert plan["python"] is not None, changed
        assert plan["reason"] != "main runs the full default suite", changed


def test_the_smoke_set_is_checked_and_a_missing_entry_fails_the_check(tmp_path):
    assert checks.smoke_check(ROOT) == []
    source(
        tmp_path,
        checks.SMOKE_FILE,
        json.dumps({"python": [{"file": "backend/tests/test_gone.py", "seconds": 1, "reason": "gone"}]}),
    )
    problems = checks.smoke_check(tmp_path)
    assert any("test_gone.py" in problem for problem in problems)
    source(tmp_path, checks.SMOKE_FILE, "[]")
    assert checks.smoke_check(tmp_path)


def test_a_file_that_reaches_tests_only_through_a_conftest_selects_its_direct_readers_and_the_smoke_set(
    tmp_path, mapped
):
    # The root conftest loads a slot script by path, the slot script reads remote.py, and remote's own test imports it.
    smoke_tree(tmp_path)
    smoke_tests = checks.smoke(tmp_path)
    source(tmp_path, "conftest.py", "SLOT = 'scripts/heavy_slot.py'\n")
    source(tmp_path, "scripts/heavy_slot.py", "REMOTE = 'scripts/remote.py'\n")
    source(tmp_path, "scripts/remote.py", "X = 1\n")
    source(tmp_path, "scripts/tests/test_remote.py", "from scripts import remote\ndef test_x(): pass\n")
    source(tmp_path, "backend/tests/test_unrelated.py", "def test_x(): pass\n")
    plan = checks.selection(["scripts/remote.py"], root=tmp_path)
    assert "scripts/tests/test_remote.py" in plan["python"]
    assert "backend/tests/test_unrelated.py" not in plan["python"]
    assert set(smoke_tests) <= set(plan["python"])
    assert any("conftest.py is reached" in note for note in plan["uncertain"])


def icon_font_tree(root):
    """#2893's shape: scripts/build-icon-font.py globs ui/app/*.js and backend/tests/test_icon_font.py runs it."""
    source(
        root,
        "scripts/build-icon-font.py",
        "from pathlib import Path\n"
        'ROOT = Path(__file__).resolve().parent.parent\nUI = ROOT / "ui"\n'
        'def used_icons():\n    return [p.read_text() for p in UI.glob("app/*.js")]\n',
    )
    source(
        root,
        "backend/tests/test_icon_font.py",
        "import importlib.util\nfrom pathlib import Path\n"
        'ROOT = Path(__file__).resolve().parents[2]\n'
        '_spec = importlib.util.spec_from_file_location("build_icon_font", ROOT / "scripts" / "build-icon-font.py")\n'
        "build = importlib.util.module_from_spec(_spec)\n_spec.loader.exec_module(build)\n"
        "def test_every_icon_in_use_is_in_the_font_manifest():\n    assert build.used_icons() is not None\n",
    )


def test_a_ui_change_selects_test_icon_font_through_the_module_that_globs_the_ui_folder(tmp_path):
    # #2893 changed ui/app/ files. backend/tests/test_icon_font.py runs scripts/build-icon-font.py, which reads each
    # ui/app/*.js: the test is reached through that module, not through a direct read of the file.
    smoke_tree(tmp_path)
    icon_font_tree(tmp_path)
    source(tmp_path, "ui/app/new.js", "export const icon = 'filter_list';\n")
    source(tmp_path, "ui/styles/new.css", ".x { color: red; }\n")
    plan = checks.selection(["ui/app/new.js"], root=tmp_path)
    assert "backend/tests/test_icon_font.py" in plan["python"]
    unrelated = checks.selection(["ui/styles/new.css"], root=tmp_path)
    assert "backend/tests/test_icon_font.py" not in unrelated["python"]


OWNED_TESTS = {  # each test the baselines/ table lists, and the module it tests
    "scripts/tests/test_lint_baseline.py": "lint_baseline",
    "scripts/tests/test_ty_baseline.py": "ty_baseline",
    "scripts/tests/test_baseline_files.py": "baseline_files",
}


def test_a_baseline_piece_runs_only_the_tests_that_own_its_folder():
    # One piece used to select 930 Python tests through the generic data path: every module that globs *.json on an
    # unknown folder reaches conftest. The owners' tests are the whole answer for a piece, however it changed.
    owners = sorted(checks.OWNED_DATA["baselines/"])
    assert set(owners) == set(OWNED_TESTS)
    for changed in (
        ["baselines/ruff/backend/hubdb.py.json"],  # changed
        ["baselines/ty/backend/store.py.json"],  # changed, in the other baseline
        ["baselines/ruff/backend/removed.py.json"],  # deleted: the piece is no longer in the tree
        ["baselines/ruff/backend/old.py.json", "baselines/ruff/backend/new.py.json"],  # renamed: old and new names
    ):
        plan = checks.selection(changed)
        assert plan["python"] == owners, changed
        assert plan["uncertain"] == [], changed
        assert not plan["caddy"] and not plan["contracts"], changed
        assert plan["reason"] == "owned data: baselines/ runs its owners' tests", changed


def test_a_piece_of_another_owned_folder_runs_only_the_test_its_folder_lists(monkeypatch):
    # The same rule holds for any folder the table lists.
    monkeypatch.setitem(checks.OWNED_DATA, "web/baselines/", ("scripts/tests/test_baseline_files.py",))
    plan = checks.selection(["web/baselines/chat.json", "web/baselines/chat-two.json"])
    assert plan["python"] == ["scripts/tests/test_baseline_files.py"]
    assert plan["uncertain"] == []


def test_a_json_outside_the_owned_folders_keeps_the_generic_path(tmp_path, mapped, monkeypatch):
    # A data file that no owner lists still runs the test that reads it, and the table changes nothing for it.
    source(tmp_path, "backend/__init__.py", "")
    source(tmp_path, "backend/tests/fixtures/contract.json", "{}\n")
    source(
        tmp_path,
        "backend/tests/test_reads_contract.py",
        "def test_x():\n    open('backend/tests/fixtures/contract.json').read()\n",
    )
    smoke_tree(tmp_path)
    changed = ["backend/tests/fixtures/contract.json"]
    plan = checks.selection(changed, root=tmp_path, added=[])
    assert "backend/tests/test_reads_contract.py" in plan["python"]
    monkeypatch.setattr(checks, "OWNED_DATA", {})
    assert checks.selection(changed, root=tmp_path, added=[]) == plan


TOP_BASELINES = re.compile(r"(?<![\w./-])baselines/")


@pytest.mark.parametrize("seconds", [1, 959, 5000])
def test_no_planned_python_vm_runs_past_the_target_however_small_the_selection(seconds):
    # A VM holds WORKERS x (target - setup) one-worker seconds (360 at 150 s with 60 s of setup), so 959 seconds take
    # three VMs, and a selection under one VM's work takes one.
    per_vm = checks.WORKERS * (checks.JOB_SECONDS - checks.SETUP_SECONDS["python"])
    counts = Counter({f"t{i}.py": 1 for i in range(seconds)})  # one-second files: the packing is exact
    split, loads = checks.groups(counts, {name: 1.0 for name in counts})
    assert len(split) == checks.job_count(seconds, "python") == max(1, math.ceil(seconds / per_vm))
    assert max(loads) / checks.WORKERS + checks.SETUP_SECONDS["python"] <= checks.JOB_SECONDS
    assert checks.overrun_warnings(loads, checks.SETUP_SECONDS["python"], checks.JOB_SECONDS, "Python") == []


def test_a_vm_planned_past_the_target_gets_a_warning():
    per_vm = checks.WORKERS * (checks.JOB_SECONDS - checks.SETUP_SECONDS["python"])
    assert checks.overrun_warnings([per_vm], checks.SETUP_SECONDS["python"], checks.JOB_SECONDS, "Python") == []
    lines = checks.overrun_warnings([960.0], checks.SETUP_SECONDS["python"], checks.JOB_SECONDS, "Python")
    assert len(lines) == 1 and lines[0].startswith("::warning::A Python VM is planned for 300s")


def test_size_groups_plans_at_the_target_and_only_stretches_toward_an_explicit_cap():
    counts = Counter({f"backend/tests/test_{i}.py": 1 for i in range(346)})
    timings = {name: 6720 / 346 for name in counts}
    # The planner's cap is its target, so a ceiling never stretches a VM: the job count is reported, not forced down.
    assert checks.MAX_JOB_SECONDS == checks.JOB_SECONDS
    sized = checks.size_groups(counts, timings, fixed=2, ceiling=8)
    assert sized["target"] == checks.JOB_SECONDS and sized["tests"] == len(sized["split"]) + 2
    # A call that names a higher cap still raises the target toward it until the count fits the ceiling.
    stretched = checks.size_groups(counts, timings, fixed=2, ceiling=8, cap=480)
    assert checks.JOB_SECONDS < stretched["target"] <= 480 and stretched["tests"] <= 8
    # Already under the ceiling, the target stays at the usual one.
    small = checks.size_groups(Counter({"a.py": 1}), {"a.py": 100}, fixed=1, ceiling=8)
    assert small["target"] == checks.JOB_SECONDS and small["tests"] == 2
    # Past the cap the plan keeps the cap's VMs and reports the count it has.
    big = Counter({f"t{i}.py": 1 for i in range(1000)})
    capped = checks.size_groups(big, {name: 100 for name in big}, ceiling=8)
    assert capped["target"] == checks.MAX_JOB_SECONDS and capped["tests"] > 8


def test_a_full_queue_group_packs_at_the_target_and_a_narrowed_one_stays_under_the_ceiling():
    """Every VM is planned at the target (150 s, setup included), queue groups too. The recorded full suite (about 25,800
    one-worker seconds) takes about 72 Python VMs; a narrowed queue group (NARROW) takes at most its shard cap."""
    assert checks.CEILING["merge_group"] == 40 and checks.QUEUE_MAX_JOB_SECONDS == checks.JOB_SECONDS
    counts = Counter({f"backend/tests/test_{i}.py": 1 for i in range(930)})
    timings = {name: 25800 / 930 for name in counts}
    queue = checks.size_groups(
        counts,
        timings,
        fixed=1,
        ceiling=checks.CEILING["merge_group"],
        cap=checks.QUEUE_MAX_JOB_SECONDS,
    )
    assert queue["target"] == checks.JOB_SECONDS and len(queue["split"]) == 72
    assert max(queue["loads"]) / checks.WORKERS + checks.SETUP_SECONDS["python"] <= checks.JOB_SECONDS + 30
    assert queue["tests"] == 72 + 1
    # A small group stays at the usual target in one VM: 10 files of 30 s is one VM.
    small = Counter({f"t{i}.py": 1 for i in range(10)})
    sized = checks.size_groups(
        small, {n: 30 for n in small}, ceiling=checks.CEILING["merge_group"], cap=checks.QUEUE_MAX_JOB_SECONDS
    )
    assert sized["target"] == checks.JOB_SECONDS and len(sized["split"]) == 1


def test_the_web_jobs_start_for_a_change_they_read_and_a_pull_request_runs_only_the_related_tests(tmp_path):
    """web build and web lint read web/ and the v2 API document's sources; vitest reads web/ alone. A pull request runs
    the tests related to the web sources it changed; a config, package, test setup or gone file, a change to the checks
    themselves, a queue group and an unreadable diff run the whole suite."""
    source(tmp_path, "backend/x_routes.py", "x = 1\n")
    source(tmp_path, "backend/models_y.py", "from pydantic import BaseModel\nclass Y(BaseModel):\n    a: int\n")
    source(tmp_path, "backend/declares.py", "@app.get('/x', **api_v2('x', 'x', 'x', 'x'))\ndef x(): pass\n")
    source(tmp_path, "backend/engine.py", "def run(): pass\n")
    source(tmp_path, "backend/tests/test_engine.py", "from pydantic import BaseModel\n")
    source(tmp_path, "web/src/kit/Button.tsx", "export const B = 1;\n")
    source(tmp_path, "web/src/kit/Button.test.tsx", "test('b', () => {});\n")
    source(tmp_path, "web/src/test/setup.ts", "\n")
    source(tmp_path, "web/vite.config.ts", "\n")
    source(tmp_path, "web/src/styles/parts.css", ".a {}\n")
    source(tmp_path, "web/src/kit/sizes.json", "{}\n")
    # Tests that read files by path, as the web app's do: a file outside web/, a folder they list, a stylesheet.
    source(tmp_path, "backend/events.py", "TOPICS = ()\n")
    source(tmp_path, "templates/catalog/ana/card.yaml", "name: Ana\n")
    here = "const here = import.meta.url;\n"
    source(
        tmp_path,
        "web/src/live/topics.test.ts",
        here + "fs.readFileSync(new URL('../../../backend/events.py', here));\n",
    )
    source(
        tmp_path, "web/src/team/Chat.test.tsx", here + "const catalog = new URL('../../../templates/catalog/', here);\n"
    )
    source(tmp_path, "web/src/motion/flight.test.ts", here + "fs.readFileSync(new URL('../styles/parts.css', here));\n")

    def web(changed, event="pull_request"):
        plan = checks.web_plan(changed, event, root=tmp_path)
        # A related run here starts from at most two files: one VM. The whole suite takes every shard.
        assert plan["shards"] == (["1/1"] if plan["tests"] == "related" else checks.web_shards())
        return plan["build"], plan["tests"], plan["related"]

    # Backend code the API document is not made from, its tests and docs start no web VM.
    for changed in (["backend/engine.py"], ["backend/tests/test_engine.py"], ["docs/api.md"], ["runner-rs/src/a.rs"]):
        assert web(changed) == (False, "none", []), changed
    # What the API types come from builds and lints the app, and runs no vitest test: the tests import no API type.
    for name in (
        "backend/x_routes.py",
        "backend/models_y.py",
        "backend/declares.py",
        "backend/openapi_v2.py",
        "backend/api_schemas/tasks.py",
        "backend/route_policy.py",
        "backend/requirements-dev.txt",
        "backend/gone_routes_module.py",
    ):
        assert web([name]) == (True, "none", []), name
    # A file outside web/ that a test reads by path runs that test on a pull request (vitest related runs a test file
    # it is given) and the whole suite in a queue group.
    assert checks.web_test_reads(tmp_path) == {
        "backend/events.py": {"web/src/live/topics.test.ts"},
        "templates/catalog/": {"web/src/team/Chat.test.tsx"},
    }
    assert web(["backend/events.py"]) == (False, "related", ["src/live/topics.test.ts"])
    assert web(["templates/catalog/ana/card.yaml", "web/src/kit/Button.tsx"]) == (
        True,
        "related",
        ["src/kit/Button.tsx", "src/team/Chat.test.tsx"],
    )
    assert web(["backend/events.py"], "merge_group") == (False, "full", [])
    assert web(["web/src/kit/Button.tsx", "web/src/kit/Button.test.tsx"]) == (
        True,
        "related",
        ["src/kit/Button.test.tsx", "src/kit/Button.tsx"],
    )
    for changed in (
        ["web/src/kit/Button.tsx", "web/vite.config.ts"],
        # vitest related follows imports, and tests read stylesheets and data by path: it would select none of them.
        ["web/src/styles/parts.css"],
        ["web/src/kit/Button.tsx", "web/src/kit/sizes.json"],
        ["web/src/test/setup.ts"],
        ["web/package-lock.json"],
        ["web/src/kit/Gone.tsx"],
        ["web/src/kit/Button.tsx", checks.PR_WORKFLOW],
        [checks.PR_WORKFLOW],
        ["scripts/pr_checks.py"],
        [],
    ):
        assert web(changed) == (True, "full", []), changed
    assert web(["web/src/kit/Button.tsx"], "merge_group") == (True, "full", [])


def test_a_related_web_run_starts_only_the_vms_its_files_need_and_the_whole_suite_takes_every_shard(tmp_path):
    """Each web-tests VM installs the web packages; a related run of a few files on six VMs left five of them with no
    test (--passWithNoTests). No matrix is empty, and no related run takes more VMs than the whole suite."""
    assert checks.web_shards() == ["1/4", "2/4", "3/4", "4/4"]
    for count, vms in ((1, 1), (12, 1), (13, 2), (30, 2), (31, 3), (60, 3), (61, 4), (400, 4)):
        related = [f"src/m{i}.ts" for i in range(count)]
        assert checks.web_shards(related) == [f"{k}/{vms}" for k in range(1, vms + 1)], count
    for count in range(1, 12):
        source(tmp_path, f"web/src/kit/M{count}.tsx", "export const M = 1;\n")
    one = checks.web_plan(["web/src/kit/M1.tsx"], "pull_request", root=tmp_path)
    assert one["tests"] == "related" and one["shards"] == ["1/1"]
    medium = [f"web/src/kit/M{i}.tsx" for i in range(1, 12)] + [f"web/src/kit/N{i}.tsx" for i in range(1, 9)]
    for name in medium[11:]:
        source(tmp_path, name, "export const N = 1;\n")
    two = checks.web_plan(medium, "pull_request", root=tmp_path)
    assert two["tests"] == "related" and two["shards"] == ["1/2", "2/2"]
    full = checks.web_plan(["web/src/kit/M1.tsx"], "merge_group", root=tmp_path)
    assert full["tests"] == "full" and full["shards"] == checks.web_shards()


def test_a_change_that_removes_a_files_last_api_declaration_still_builds_the_web(tmp_path):
    """The web app still calls the operation a removed declaration made, so the side the change starts from counts too;
    a base git cannot read builds it."""

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=t", "-c", "user.email=t@acme.example", *args], cwd=tmp_path, text=True
        ).strip()

    git("init", "-q", "-b", "main")
    source(tmp_path, "backend/why_here.py", "@app.get('/x', **api_v2('x', 'x', 'x', 'x'))\ndef x(): pass\n")
    source(tmp_path, "backend/engine.py", "def run(): pass\n")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    base = git("rev-parse", "HEAD")
    source(tmp_path, "backend/why_here.py", "def x(): pass\n")
    source(tmp_path, "backend/engine.py", "def run(): return 1\n")
    source(tmp_path, "backend/new_plain.py", "VALUE = 1\n")
    git("add", "-A")
    git("commit", "-q", "-m", "head")

    def build(changed, base=base):
        return checks.web_plan(changed, "pull_request", base=base, head="HEAD", root=tmp_path)["build"]

    assert build(["backend/why_here.py"])
    assert not build(["backend/engine.py"]) and not build(["backend/new_plain.py"])  # new: no side declares
    assert checks.text_at(base, "backend/new_plain.py", tmp_path) == ""
    assert build(["backend/engine.py"], base="no-such-revision")


def test_every_file_a_web_test_reads_by_path_outside_web_starts_the_tests_that_read_it():
    """web_test_reads finds a read by its relative literal. Each web test's fs call takes a form it sees: a literal or a
    literal list resolved against the test's module, or a URL built on a folder literal."""
    reads = checks.web_test_reads()
    for path, test in (
        ("backend/events.py", "web/src/live/topics.contract.test.ts"),
        ("backend/page-kit/1.js", "web/src/conversation/pageKit.test.ts"),
        ("templates/catalog/", "web/src/features/team/TeammateChat.test.tsx"),
        ("backend/tests/fixtures/mention_ranking.json", "web/src/conversation/mentions.test.ts"),
        ("backend/health.py", "web/src/features/settings/fixes.contract.test.ts"),
        ("backend/company_billing.py", "web/src/features/settings/fixes.contract.test.ts"),
    ):
        assert test in reads[path], path
    assert all((ROOT / path).exists() for path in reads), "a web test reads a path that is gone"
    base = r"(?:here|import\.meta\.url)"
    for test in sorted((ROOT / "web/src").rglob("*.test.*")):
        text = test.read_text()
        name = test.relative_to(ROOT).as_posix()
        assert not re.search(r"path\.(join|resolve)|process\.cwd\(|__dirname|fileURLToPath", text), name
        assert not re.search(r"(?<!fs\.)\b(readFileSync|readdirSync|existsSync|statSync)\((?!\w+: )", text), name
        for line in (line for line in text.splitlines() if re.search(r"\bfs\.\w+\(", line)):
            arg = re.search(r"\bfs\.\w+\((.*)", line).group(1)
            folders = re.findall(rf"const (\w+) = new URL\('[^']+/', {base}\)", text)
            item = re.search(r"\[\s*'[^']+'(?:,\s*'[^']+')*\s*\]\.map\(\((\w+)\) =>", line)
            assert (
                re.match(rf"new URL\('[^']+', {base}\)", arg)
                or (item and arg.startswith(f"new URL({item.group(1)}, "))
                or any(re.match(rf"(new URL\(`[^`]*`, )?{folder}\b", arg) for folder in folders)
            ), f"{name}: {line.strip()}"


def test_every_suite_with_results_uploads_them_split_contracts_lanes_included():
    """diff_coverage.py and the timings read results-<suite>: a contracts lane split at the target is contracts-1, -2."""
    steps = workflow_jobs()["jobs"]["tests"]["steps"]
    upload = next(step for step in steps if (step.get("with") or {}).get("name") == "results-${{ matrix.suite }}")
    prefixes = re.findall(r"startsWith\(matrix\.suite, '([^']+)'\)", upload["if"])
    assert "==" not in upload["if"] and upload["if"].startswith("always() && (")
    for suite in ("python-1", "contracts", "contracts-1", "contracts-2", "conformance"):
        assert any(suite.startswith(prefix) for prefix in prefixes), suite
    assert not any("selection".startswith(prefix) for prefix in prefixes)


def test_the_web_tests_job_runs_the_related_files_from_the_plan_or_its_shard_of_the_whole_suite(tmp_path):
    job = workflow_jobs()["jobs"]["web-tests"]
    assert job["strategy"]["matrix"]["shard"] == "${{ fromJSON(needs.plan.outputs.web_shards) }}"
    step = next(step for step in job["steps"] if step.get("name") == "Web tests (vitest)")
    (tmp_path / "web").mkdir()
    (tmp_path / "ci-plan.json").write_text(json.dumps({"web": {"related": ["src/a b.tsx", "src/c.ts"]}}))
    (tmp_path / "npx").write_text('#!/bin/sh\nprintf "%s|" "$@" > ../npx-args\n')
    (tmp_path / "npx").chmod(0o755)
    for mode, expected in (
        ("related", "--no-install|vitest|related|--run|--passWithNoTests|--shard=2/6|src/a b.tsx|src/c.ts|"),
        ("full", "--no-install|vitest|run|--shard=2/6|"),
    ):
        env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "MODE": mode, "SHARD": "2/6"}
        subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, env=env, check=True, capture_output=True)
        assert (tmp_path / "npx-args").read_text() == expected, mode


def test_the_formal_gate_runs_for_its_inputs_a_selection_reaching_a_traced_harness_and_the_checks_themselves():
    # The local gate's rule, kept equal: scripts/check.sh skips the formal models outside it.
    check_sh = (ROOT / "scripts" / "check.sh").read_text()
    assert re.search(r"^formal_inputs='([^']*)'$", check_sh, re.M).group(1) == checks.FORMAL_INPUTS
    for name in (
        "formal/HeldWrites.tla",
        "scripts/check_formal.py",
        "web/src/data/held.ts",
        "web/src/live/stream.trace.test.ts",
        "web/src/features/calls/queries.ts",
        "web/src/api/client.ts",
        "backend/execution_claims.py",
        "backend/modules/channels/calls/calls.py",
        "backend/tests/helpers/formal_trace.py",
        "runner-rs/src/keeper.rs",
        "runner-rs/src/updater.rs",
        "runner-rs/Cargo.lock",
        "pytest.ini",  # check_formal.py's pytest runs inherit its options
        checks.PR_WORKFLOW,
        "scripts/pr_checks.py",
    ):
        assert checks.formal_check([name], []), name
    for name in ("backend/task_engine.py", "web/src/features/inbox/InboxCard.tsx", "docs/api.md", "relay-rs/src/a.rs"):
        assert not checks.formal_check([name], ["backend/tests/test_task_engine.py"]), name
    # A change whose whole selection reaches a traced backend harness runs it, whatever narrowing keeps.
    assert checks.formal_check(["backend/store.py"], ["backend/tests/test_formal_execution_trace.py"])
    # The full suite (main) and an unreadable diff run it.
    assert checks.formal_check(["backend/task_engine.py"], None) and checks.formal_check([], [])


def test_the_formal_gate_leaves_out_the_runner_traces_only_for_a_change_they_do_not_read():
    for name in (
        "runner-rs/src/drain.rs",
        "formal/RunnerUpdateDrain.tla",
        "scripts/check_formal.py",
        checks.PR_WORKFLOW,
    ):
        assert checks.formal_rust(["backend/store.py", name]), name
    assert checks.formal_rust([])  # a diff that could not be read
    assert not checks.formal_rust(["backend/execution.py", "web/src/data/held.ts", "relay-rs/src/main.rs"])
    # Every file the crate compiles in from outside itself is an input: without it the traces would not build.
    crate = checks.ROOT / "runner-rs"
    for source in crate.rglob("src/**/*.rs"):
        for path in re.findall(r'include_(?:str|bytes)!\(\s*"([^"]+)"', source.read_text(encoding="utf-8")):
            target = (source.parent / path).resolve()
            if not target.is_relative_to(crate):
                name = target.relative_to(checks.ROOT).as_posix()
                assert checks.formal_rust([name]), f"{source.name} compiles in {name}: add it to FORMAL_RUST"


def test_a_plan_writes_the_web_and_formal_outputs_its_jobs_read(tmp_path, monkeypatch, mapped):
    fake_collection(monkeypatch, lambda: Counter({"backend/tests/test_task_engine.py": 2}))
    monkeypatch.setattr(checks, "image_checks", lambda changed: None)
    monkeypatch.setattr(checks, "merge_parent", lambda base: base)
    monkeypatch.setattr(checks, "changed_files", lambda base, head="HEAD", only=None: [] if only else changed)
    monkeypatch.setattr(checks, "script_changes", lambda base, head, changed, root=None: [])
    output = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    changed = ["web/src/data/held.ts"]
    plan = checks.prepare("pull_request", "base", tmp_path / "plan.json", head="HEAD", light=True)
    written = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert plan["web"]["related"] == ["src/data/held.ts"] and plan["formal"] is True
    assert written["web"] == "true" and written["web_tests"] == "related" and written["formal"] == "true"
    assert written["formal_rust"] == "false"  # held.ts is no input of the runner's traces
    assert json.loads(written["web_shards"]) == plan["web"]["shards"]
    assert json.loads((tmp_path / "plan.json").read_text())["web"]["related"] == ["src/data/held.ts"]


def test_queue_jobs_start_only_for_a_change_to_their_folders_and_all_start_for_an_unreadable_diff(mapped):
    assert checks.queue_jobs(["backend/task_engine.py", "web/src/main.tsx"]) == dict.fromkeys(
        checks.QUEUE_JOB_PATHS, False
    )
    # The screen relay is a Rust crate the lint checks, and the Caddy image compiles it.
    assert checks.queue_jobs(["relay-rs/src/main.rs"]) == {"rust_lint": True, "advisories": False, "desktop": False}
    assert checks.selection(["relay-rs/src/main.rs"])["caddy"]
    for name in ("runner-rs/src/sessions.rs", "tools/release-command/src/main.rs", "contracts/runner/schema.json"):
        assert checks.queue_jobs([name])["rust_lint"], name
    assert checks.queue_jobs(["scripts/rust_checks.sh"])["rust_lint"]
    # Electron desktop shell lives under desktop/; legacy app/ paths start no desktop job.
    assert checks.queue_jobs(["desktop/src/main/main.ts"]) == {"rust_lint": False, "advisories": False, "desktop": True}
    assert checks.queue_jobs(["app/src/main.rs"]) == {"rust_lint": False, "advisories": False, "desktop": False}
    # The advisory scan starts for a dependency input: a lock, a vendored library, an inventory or the gate itself.
    for name in (
        "backend/requirements-dev.txt",
        "package-lock.json",
        "web/package-lock.json",
        "runner-rs/Cargo.lock",
        "app/tests/glib-backport/Cargo.lock",
        "templates/employee-repo/ui/vendor/js-yaml.min.js",
        "scripts/advisories/allowlist.json",
        "scripts/osv_gate.py",
        "scripts/pinned_tool.sh",
    ):
        assert checks.queue_jobs([name])["advisories"], name
    assert not checks.queue_jobs(["backend/requirements.in", "web/src/vendor.ts", "Cargo.toml"])["advisories"]
    # Anchored at the root: a script named rust_checks.sh deeper in the tree is not the Rust gate.
    assert checks.queue_jobs(["backend/app/x.py", "docs/app/x.md", "scripts/tests/rust_checks.sh"]) == dict.fromkeys(
        checks.QUEUE_JOB_PATHS, False
    )
    # A diff that could not be read (or is empty) never skips a job.
    assert checks.queue_jobs([]) == dict.fromkeys(checks.QUEUE_JOB_PATHS, True)


def test_the_plan_decides_the_queue_jobs_on_both_tiers_and_a_group_checks_its_merge_commit_without_a_static_vm(
    tmp_path, monkeypatch, mapped
):
    fake_collection(monkeypatch, lambda: Counter({"backend/tests/test_task_engine.py": 2}))
    monkeypatch.setattr(checks, "image_checks", lambda changed: None)
    monkeypatch.setattr(
        checks,
        "changed_files",
        lambda base, head="HEAD", only=None: [] if only else ["runner-rs/src/main.rs", "backend/task_engine.py"],
    )
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    plan = checks.prepare("merge_group", "queue-base", tmp_path / "plan.json", head="queue-head")
    assert plan["queue_jobs"] == {"rust_lint": True, "advisories": False, "desktop": False}
    lines = output.read_text().splitlines()
    assert {"rust_lint=true", "advisories=false", "desktop=false"} <= set(lines)
    # A ready pull request runs the same jobs under the same conditions (PR checks == queue checks), so its plan writes
    # the same outputs from its own diff.
    monkeypatch.setattr(checks, "merge_parent", lambda base: base)
    output.write_text("")
    plan = checks.prepare("pull_request", "pr-base", tmp_path / "plan.json")
    assert plan["queue_jobs"] == {"rust_lint": True, "advisories": False, "desktop": False}
    assert {"rust_lint=true", "advisories=false", "desktop=false"} <= set(output.read_text().splitlines())

    jobs = workflow_jobs()["jobs"]
    outputs = jobs["plan"]["outputs"]
    assert "desktop-app" not in jobs
    for job, output_name in (("rust-lint", "rust_lint"), ("advisories", "advisories"), ("desktop", "desktop")):
        assert outputs[output_name] == f"${{{{ steps.plan.outputs.{output_name} }}}}", job
        assert jobs[job]["needs"] == "plan", job
        assert f"needs.plan.outputs.{output_name} == 'true'" in jobs[job]["if"], job
        # The plan decided: no step inside the job diffs the branch again.
        assert not any("git diff" in str(step.get("run", "")) for step in jobs[job]["steps"]), job
    assert jobs["desktop"]["env"]["ELECTRON_SKIP_BINARY_DOWNLOAD"] == "1"
    # The static checks VM runs on pull requests only; a queue group's merge commit checks job runs in its place.
    assert "github.event_name == 'pull_request'" in jobs["static"]["if"]


def test_a_queue_group_runs_every_whole_tree_static_check_on_its_merge_commit_beside_its_tests(tmp_path):
    """Two pull requests can pass their own static checks and break a whole-tree one together (a route one removes and
    the other calls), so a queue group runs those on its merge commit. They run on their own VM beside the plan and the
    tests: nothing waits for them but the gate, so they hold no test VM back."""
    jobs = workflow_jobs()["jobs"]
    job = jobs["merge-checks"]
    assert job["if"] == "${{ github.event_name == 'merge_group' }}" and "needs" not in job
    assert "merge-checks" in jobs["checks"]["needs"]
    assert "merge-checks" not in str(jobs["tests"]["needs"])
    assert "merge_commit_checks" not in str(jobs["plan"])
    steps = job["steps"]
    names = [str(step.get("name", "")) for step in steps]
    install = names.index("Install (five minutes per attempt, one retry)")
    run = names.index("Merge commit checks")
    assert install < names.index("Cache pinned tools") < run == len(steps) - 1
    assert 'merge_commit_checks.sh "$BASE_SHA" "$QUEUE_HEAD"' in steps[run]["run"]
    assert steps[run]["env"]["QUEUE_HEAD"] == "${{ github.event.merge_group.head_sha }}"
    assert job["timeout-minutes"] <= 12
    script = (ROOT / "scripts/ci/merge_commit_checks.sh").read_text()
    # Every static check runs on the merge commit too, the per-file ones included: they share configuration (a lint rule
    # one pull request turns on can fail the other's new code).
    static = [str(step.get("run", "")) for step in jobs["static"]["steps"] if step.get("run")]
    found = {re.search(r"scripts/[\w/]+\.(?:py|sh)", run).group(0) for run in static if "scripts/" in run}
    found -= {"scripts/ci_install.sh"}  # the static job's install, which the merge commit checks job has already done
    found |= {"-m backend.openapi_v2 --check", "npm ci --ignore-scripts", "pinned_tool.sh actionlint"}
    assert found >= {
        "scripts/check_migration_order.py",
        "scripts/lint.sh",
        "scripts/check_node_types.py",
        "scripts/check_types.sh",
    }
    for name in found:
        assert name in script, name
    assert 'LINT_BASE_REF="$base"' in script and 'TY_BASE_REF="$base"' in script

    # Each check runs even after one fails, and any failure fails the script.
    fake = tmp_path / "repo"
    (fake / "scripts/ci").mkdir(parents=True)
    (fake / "scripts/ci/merge_commit_checks.sh").write_text(script)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls"
    for tool, code in (("python3", 0), ("bash", 1), ("uvx", 0), ("npm", 0)):
        stub = bin_dir / tool
        stub.write_text(f'#!/bin/sh\necho "{tool} $*" >> {log}\nexit {code}\n')
        stub.chmod(0o755)
    result = subprocess.run(
        ["/bin/bash", str(fake / "scripts/ci/merge_commit_checks.sh"), "base", "head"],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    calls = log.read_text().splitlines()
    bash_checks = sum(line.startswith("check bash ") for line in script.splitlines())
    assert sum(call.startswith("bash ") for call in calls) == bash_checks  # every check ran past the first failure
    assert calls[-1] == "bash scripts/pinned_tool.sh actionlint"


def test_a_queue_group_supersedes_only_the_older_queue_groups_of_its_own_pull_request():
    runs = [
        {"id": 1, "run_number": 10, "event": "merge_group", "head_branch": "gh-readonly-queue/main/pr-2905-aaa111"},
        {"id": 2, "run_number": 11, "event": "merge_group", "head_branch": "gh-readonly-queue/main/pr-2905-bbb222"},
        {"id": 3, "run_number": 11, "event": "merge_group", "head_branch": "gh-readonly-queue/main/pr-2906-ccc333"},
        {"id": 4, "run_number": 13, "event": "merge_group", "head_branch": "gh-readonly-queue/main/pr-2905-ddd444"},
        {"id": 5, "run_number": 9, "event": "pull_request", "head_branch": "pr-2905-push"},
    ]
    head = "refs/heads/gh-readonly-queue/main/pr-2905-eee555"
    assert checks.superseded_runs(runs, head, 12) == [1, 2]
    assert checks.superseded_runs(runs, "refs/heads/some-branch", 12) == []


def test_only_a_group_the_queue_already_dropped_is_cancelled():
    """A cancelled group that is still live fails `checks` and ejects its pull request (#3380), so the cancel step
    cancels a group only once GitHub has deleted its gh-readonly-queue ref; any other answer keeps it."""

    def answer(returncode, stderr):
        calls = []

        def run(args, **_):
            calls.append(args)
            return subprocess.CompletedProcess(args, returncode, "", stderr)

        return run, calls

    branch = "gh-readonly-queue/main/pr-3380-4f5617e0"
    run, calls = answer(1, "gh: Not Found (HTTP 404)\n")
    assert checks.queue_ref_dropped("o/r", branch, run=run)
    assert calls == [["gh", "api", f"repos/o/r/git/ref/heads/{branch}", "--silent"]]
    assert not checks.queue_ref_dropped("o/r", branch, run=answer(0, "")[0])  # still the live entry
    assert not checks.queue_ref_dropped("o/r", branch, run=answer(1, "gh: Server Error (HTTP 502)\n")[0])
    run, calls = answer(1, "gh: Not Found (HTTP 404)\n")
    assert not checks.queue_ref_dropped("o/r", "main", run=run) and calls == []


def test_checks_names_the_step_that_failed_when_a_leg_ended_cancelled():
    step = workflow_jobs()["jobs"]["checks"]["steps"][0]
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert 'select(.conclusion == "failure")' in step["run"] and "cancelled from outside" in step["run"]
    assert step["run"].rstrip().endswith('exit "$status"')


def test_a_queue_group_cancels_older_groups_for_its_pull_request_and_no_pull_request_run_is_affected():
    import yaml

    doc = yaml.safe_load((ROOT / ".github" / "workflows" / "pr-checks.yml").read_text())
    plan = doc["jobs"]["plan"]
    assert plan["permissions"]["actions"] == "write"
    step = next(s for s in plan["steps"] if s.get("name") == "Cancel older queue groups for this pull request")
    assert "github.event_name == 'merge_group'" in step["if"] and step.get("continue-on-error") is True
    assert "cancel-superseded" in step["run"] and "--head-ref" in step["run"] and "--run-number" in step["run"]
    # Pull requests keep their own group, keyed on the number, so no queue group can share it.
    assert doc["concurrency"]["group"] == "pr-checks-${{ github.event.pull_request.number || github.ref }}"


# `scripts/pr_checks.py local`: a builder runs the tests the PR checks would select, on its own computer, before it marks
# a draft ready. Its last line is a receipt the review gate takes for that exact head (backend/test_receipts.py). These
# live here, not in a file of their own: a test file that imports pr_checks runs on every test file change.


LOCAL_PLAN = {
    "python": ["tests/test_app.py"],
    "caddy": False,
    "contracts": False,
    "conformance": False,
    "rust": [],
    "reason": "measured dependency map",
    "uncertain": [],
}


def local_git(root, *args):
    return subprocess.check_output(
        ["git", "-c", "user.name=t", "-c", "user.email=t@acme.example", *args], cwd=root, text=True
    ).strip()


@pytest.fixture
def branch(tmp_path, monkeypatch):
    """A branch with one change on top of main, the selection fixed, and every command recorded instead of run."""
    local_git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "app.py").write_text("x = 1\n")
    local_git(tmp_path, "add", "-A")
    local_git(tmp_path, "commit", "-qm", "Start")
    local_git(tmp_path, "checkout", "-qb", "feature")
    (tmp_path / "app.py").write_text("x = 2\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_app.py").write_text("def test_x(): pass\n")
    local_git(tmp_path, "add", "-A")
    local_git(tmp_path, "commit", "-qm", "Change")
    seen = {}

    def select(changed, event="pull_request", **kwargs):
        seen.update(changed=changed, event=event, base=kwargs.get("base"))
        return dict(seen.get("plan", LOCAL_PLAN))

    monkeypatch.setattr(checks, "selection", select)

    def narrow(picked, changed, event, **kwargs):
        seen.update(narrowed=event)
        return seen["narrow"](picked) if "narrow" in seen else picked

    monkeypatch.setattr(checks, "narrow", narrow)
    monkeypatch.setattr(checks, "DependencyMap", lambda root, workers=1: "graph")
    monkeypatch.setattr(
        checks, "collected", lambda files, root=None: seen.get("counts", Counter(dict.fromkeys(files, 1)))
    )

    monkeypatch.delenv("TICO_HEAVY_REMOTE", raising=False)
    commands = []
    answers = {}
    during = {}  # what happens in the checkout while a command runs
    envs = []

    def execute(command, **kwargs):
        commands.append(command)
        envs.append(kwargs.get("env") or {})
        for key, act in during.items():
            if key in " ".join(command):
                act()
        key = next((k for k in answers if k in " ".join(command)), None)
        answer = answers.get(key, (0, ""))
        # A list answers each call in turn, its last item from then on.
        code, out = (answer.pop(0) if len(answer) > 1 else answer[0]) if isinstance(answer, list) else answer
        return SimpleNamespace(returncode=code, stdout=out, stderr="")

    return SimpleNamespace(
        root=tmp_path,
        head=local_git(tmp_path, "rev-parse", "HEAD"),
        seen=seen,
        commands=commands,
        answers=answers,
        during=during,
        envs=envs,
        run=lambda **kw: checks.local(base="main", root=tmp_path, execute=execute, **kw),
    )


def test_a_local_run_picks_what_the_light_pull_request_run_picks(branch, capsys, monkeypatch):
    # Nov 17: the whole pull_request selection picked 988 test files for a CLAUDE.md-only change and ran past 15 minutes
    # on a builder's computer, while the pull request run (plan --light) is capped at ten VMs. Local runs the light plan.
    (branch.root / "tests" / "test_far.py").write_text("def test_y(): pass\n")
    (branch.root / "tests" / "test_slow_only.py").write_text("def test_z(): pass\n")
    local_git(branch.root, "add", "-A")
    local_git(branch.root, "commit", "-qm", "More tests")
    branch.seen["plan"] = {
        **LOCAL_PLAN,
        "python": ["tests/test_app.py", "tests/test_far.py", "tests/test_slow_only.py"],
    }
    monkeypatch.setattr(
        checks, "committed_timings", lambda root=None: {"tests/test_app.py": 5, "tests/test_far.py": 50}
    )

    def narrow(picked):
        record = {"budget_seconds": 10, "smoke": False, "smoke_unless_capped": [], "left_transitive": []}
        record["tier"] = {"tests/test_app.py": 0, "tests/test_far.py": 2, "tests/test_slow_only.py": 2}
        return {**picked, "narrow": record}

    branch.seen["narrow"] = narrow
    # test_slow_only holds no default test, so the plan drops it, as prepare does from collect()'s counts.
    branch.seen["counts"] = Counter({"tests/test_app.py": 1, "tests/test_far.py": 3})
    assert branch.run() == 0
    assert branch.seen["narrowed"] == "pull_request"
    test, _ = pytest_leg(branch.commands[0])
    assert test[-1] == "tests/test_app.py" and "tests/test_far.py" not in test  # over the light run's time budget
    assert "light pull request plan" in capsys.readouterr().out
    # When collection cannot say what a file holds, nothing is capped: when unsure, run more.
    branch.commands.clear()
    branch.seen["counts"] = None
    assert branch.run() == 0
    assert pytest_leg(branch.commands[0])[0][-3:] == [
        "tests/test_app.py",
        "tests/test_far.py",
        "tests/test_slow_only.py",
    ]
    # --full keeps the old, whole selection, without narrowing.
    branch.commands.clear()
    del branch.seen["narrowed"]
    assert branch.run(full=True) == 0
    assert "narrowed" not in branch.seen
    assert "tests/test_far.py" in pytest_leg(branch.commands[0])[0]


def test_local_collection_counts_every_selected_file_whatever_pytest_addopts_says(tmp_path, monkeypatch):
    # Review of #4086: an inherited PYTEST_ADDOPTS filter made collection leave a selected file uncounted, so the cap
    # dropped it and its failing test never ran. The real collector, as the run, ignores it.
    (tmp_path / "test_a.py").write_text("def test_keep(): pass\n")
    (tmp_path / "test_b.py").write_text("def test_other(): assert False\n")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k keep")
    assert checks.collected(["test_a.py", "test_b.py"], root=tmp_path) == Counter({"test_a.py": 1, "test_b.py": 1})


def pytest_leg(command):
    """The pytest command and the report check of a Python leg, as heavy.sh is given them: bash -c '<pytest>; ...'."""
    script = command[command.index("-c") + 1]
    first, rest = script.split("; code=$?;", 1)
    return shlex.split(first), shlex.split(rest.split("exec ", 1)[1].split(";", 1)[0])


def receipt_line(out):
    return out.strip().splitlines()[-1]


def gate(line, head):
    """What the review gate reads from this line posted on the owner's ticket."""
    task = {"id": "t1", "owner_id": "bot:builder", "messages": [{"id": "m1", "sender_id": "bot:builder", "body": line}]}
    return test_receipts.at_head(task, head)[0]


def test_a_local_pass_runs_the_ci_selection_and_prints_a_receipt_the_review_gate_takes_at_that_head(branch, capsys):
    assert branch.run() == 0
    # The same selection a pull request's plan makes: the branch's own change, as a pull request event.
    assert branch.seen["changed"] == ["app.py", "tests/test_app.py"] and branch.seen["event"] == "pull_request"
    (python,) = branch.commands
    assert python[2:4] == ["bash", "-c"]
    test, check = pytest_leg(python)
    assert test[-1] == "tests/test_app.py" and "pytest" in test and test[test.index("-n") + 1] == "2"
    assert check[1:3] == ["scripts/pr_checks.py", "junit-ran"]  # a leg whose every test skipped is no pass
    # Heavy local runs share the computer's slots (scripts/heavy.sh), as a bot's full suite does.
    assert all(c[1].endswith("scripts/heavy.sh") for c in branch.commands)
    line = receipt_line(capsys.readouterr().out)
    assert len(branch.head) == 40 and branch.head in line
    assert test_receipts.recognise(line) == {"head": branch.head, "status": "passed", "text": line}
    assert gate(line, branch.head) == "passed"
    assert gate(line, "f" * 40) == "stale"  # a later push needs a new receipt


def test_a_local_failure_stops_and_prints_a_failed_receipt_that_blocks_the_head(branch, capsys):
    branch.seen["plan"] = {**LOCAL_PLAN, "contracts": True}
    branch.answers["pytest"] = (1, "")
    assert branch.run() == 1
    assert len(branch.commands) == 1  # the contract tests never start after a red Python run
    line = receipt_line(capsys.readouterr().out)
    assert test_receipts.recognise(line)["status"] == "failed" and gate(line, branch.head) == "failed"


def test_a_leg_that_collects_nothing_fails_like_ci(branch, capsys):
    # pytest exits 5 when it runs no test, such as every module skipping at import; CI's run counts that as red.
    branch.answers["pytest"] = (5, "")
    assert branch.run() == 1
    line = receipt_line(capsys.readouterr().out)
    assert gate(line, branch.head) == "failed"


def test_uncommitted_changes_get_no_receipt_and_run_nothing(branch, capsys):
    (branch.root / "app.py").write_text("x = 3\n")
    assert branch.run() == 2
    out = capsys.readouterr()
    assert branch.commands == [] and branch.head not in out.out + out.err
    assert not test_receipts.SHA.search(out.out)


def test_an_untracked_file_gets_no_receipt_and_runs_nothing(branch, capsys):
    # An uncommitted module or fixture could make the tests pass where the named commit fails, whatever git status
    # is set to show.
    local_git(branch.root, "config", "status.showUntrackedFiles", "no")
    (branch.root / "tests" / "helper.py").write_text("x = 1\n")
    assert branch.run() == 2
    assert branch.commands == [] and not test_receipts.SHA.search(capsys.readouterr().out)


def test_a_commit_or_edit_during_the_run_gets_no_receipt_and_leaves_the_draft_alone(branch, capsys):
    view = {"number": 7, "headRefOid": branch.head, "isDraft": True, "url": "https://github.com/acme/app/pull/7"}
    branch.answers["gh pr view"] = (0, json.dumps(view))
    for change in ("edit", "commit"):
        branch.commands.clear()

        def during(change=change):
            (branch.root / "app.py").write_text(f"x = {change!r}\n")
            if change == "commit":
                local_git(branch.root, "commit", "-qam", "During the run")

        branch.during["pytest"] = during
        assert branch.run(ready=True) == 2, change
        assert not any(c[:3] == ["gh", "pr", "ready"] for c in branch.commands), change
        assert not test_receipts.SHA.search(capsys.readouterr().out), change


def test_a_python_leg_that_runs_no_test_is_no_pass(tmp_path, monkeypatch):
    # As CI's run(): a leg whose every test skipped proves nothing. The check runs inside the leg's own command, so it
    # holds on a RunsOn VM too, where the report is written.
    report = tmp_path / "local-python.xml"
    assert not checks.junit_ran(report)
    report.write_text(
        '<testsuite><testcase name="a"><skipped/></testcase><testcase name="b"><skipped/></testcase></testsuite>'
    )
    assert not checks.junit_ran(report)
    monkeypatch.setattr("sys.argv", ["pr_checks.py", "junit-ran", str(report)])
    assert checks.main() == 1
    report.write_text('<testsuite><testcase name="a"><skipped/></testcase><testcase name="b"/></testsuite>')
    assert checks.junit_ran(report)
    monkeypatch.setattr("sys.argv", ["pr_checks.py", "junit-ran", str(report)])
    assert checks.main() == 0


def test_a_fail_fast_cancel_names_the_first_failing_tests(tmp_path, monkeypatch, capsys):
    # The leg that failed cancels the run, so it shows "cancelled" too; its error names what failed instead.
    (tmp_path / "python-7.xml").write_text(
        '<testsuite><testcase classname="backend.tests.test_thread_halfway" name="test_bounded"><failure message="x"/>'
        '</testcase><testcase classname="backend.tests.test_ok" name="test_fine"/>'
        '<testcase classname="backend.tests.test_b" name="test_err"><error message="y"/></testcase></testsuite>'
    )
    (tmp_path / "python-7-base.xml").write_text(
        '<testsuite><testcase classname="backend.tests.test_base" name="test_unrelated"><error/></testcase></testsuite>'
    )
    (tmp_path / "broken.xml").write_text("<testsuite")
    assert checks.junit_failed([tmp_path / "python-7.xml"], limit=1) == [
        "test_thread_halfway.py::test_bounded",
        "and 1 more",
    ]
    monkeypatch.setattr("sys.argv", ["pr_checks.py", "failed", str(tmp_path)])
    assert not checks.main()
    assert capsys.readouterr().out.strip() == "test_thread_halfway.py::test_bounded, test_b.py::test_err"
    workflow = (ROOT / ".github/workflows/pr-checks.yml").read_text()
    assert "pr_checks.py failed ci-results" in workflow and "::error title=${SUITE} failed::" in workflow


def test_a_leg_passes_only_when_pytest_passed_and_a_test_ran_and_keeps_pytests_own_code(tmp_path):
    # A stand-in interpreter answers pytest with $PYTEST and the report check with $CHECK.
    python = tmp_path / "python"
    python.write_text(
        '#!/bin/sh\ncase "$*" in *"-m pytest"*) exit "$PYTEST" ;; *junit-ran*) exit "$CHECK" ;; esac\nexit 9\n'
    )
    python.chmod(0o755)
    leg = checks.pytest_leg(str(python), 2, "python", ["tests/test_app.py"])
    for pytest_code, check_code, expected in ((0, 0, 0), (0, 1, 1), (1, 0, 1), (5, 0, 5), (5, 1, 5)):
        env = {**os.environ, "PYTEST": str(pytest_code), "CHECK": str(check_code)}
        assert subprocess.run(leg, cwd=tmp_path, env=env).returncode == expected, (pytest_code, check_code)


def test_an_inherited_pytest_addopts_never_reaches_the_selected_run(branch, monkeypatch):
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k nothing")
    assert branch.run() == 0
    assert branch.envs[0] and "PYTEST_ADDOPTS" not in branch.envs[0]


def test_what_ci_alone_runs_is_named_and_the_receipt_still_passes(branch, monkeypatch, capsys):
    branch.seen["plan"] = {**LOCAL_PLAN, "conformance": True, "rust": ["runner-rs"]}
    assert branch.run() == 0
    assert len(branch.commands) == 1  # the Python leg only: conformance is left to CI
    line = receipt_line(capsys.readouterr().out)
    assert "conformance, rust-tests" in line
    assert gate(line, branch.head) == "passed"


def test_contract_tests_run_as_the_pull_request_runs_them(branch):
    branch.seen["plan"] = {**LOCAL_PLAN, "python": [], "contracts": True}
    assert branch.run() == 0
    (command,) = branch.commands
    test, _ = pytest_leg(command)
    assert test[test.index("-m", test.index("pytest") + 1) + 1] == "slow"
    assert test[-len(checks.CONTRACT_TESTS) :] == list(checks.CONTRACT_TESTS)


def test_a_remote_run_names_the_interpreter_the_vm_has_not_this_computers_path(branch, monkeypatch):
    # scripts/heavy.sh sends the command to a RunsOn VM (TICO_HEAVY_REMOTE=1), whose venv is python3 on its PATH.
    assert branch.run() == 0
    test, check = pytest_leg(branch.commands[0])
    assert test[0] == check[0] == sys.executable
    branch.commands.clear()
    monkeypatch.setenv("TICO_HEAVY_REMOTE", "1")
    assert branch.run() == 0
    test, check = pytest_leg(branch.commands[0])
    assert test[:3] == ["python3", "-m", "pytest"] and check[0] == "python3"
    # The report path is relative and ignored, so the VM can write it and the checkout stays clean.
    report = next(a.split("=", 1)[1] for a in test if a.startswith("--junitxml="))
    assert report.startswith("ci-results/") and check[-1] == report


def test_a_change_that_selects_no_tests_still_gets_a_passing_receipt(branch, capsys):
    branch.seen["plan"] = {**LOCAL_PLAN, "python": []}
    assert branch.run() == 0
    assert branch.commands == []
    assert gate(receipt_line(capsys.readouterr().out), branch.head) == "passed"


def test_ready_marks_the_draft_ready_only_after_a_pass_at_the_pull_requests_own_head(branch, capsys):
    view = {"number": 7, "headRefOid": branch.head, "isDraft": True, "url": "https://github.com/acme/app/pull/7"}
    branch.answers["gh pr view"] = (0, json.dumps(view))
    assert branch.run(ready=True) == 0
    assert branch.commands[-1][:4] == ["gh", "pr", "ready", "7"]
    assert gate(receipt_line(capsys.readouterr().out), branch.head) == "passed"


def test_ready_leaves_a_pull_request_that_is_already_ready_alone(branch):
    view = {"number": 7, "headRefOid": branch.head, "isDraft": False, "url": "https://github.com/acme/app/pull/7"}
    branch.answers["gh pr view"] = (0, json.dumps(view))
    assert branch.run(ready=True) == 0
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in branch.commands)


def test_ready_refuses_before_testing_when_the_pull_request_head_is_not_this_commit(branch, capsys):
    view = {"number": 7, "headRefOid": "a" * 40, "isDraft": True, "url": "https://github.com/acme/app/pull/7"}
    branch.answers["gh pr view"] = (0, json.dumps(view))
    assert branch.run(ready=True) == 1
    assert [c[:3] for c in branch.commands] == [["gh", "pr", "view"]]  # no tests, no ready
    assert "push" in capsys.readouterr().err


def test_ready_leaves_the_draft_alone_when_a_push_moved_its_head_during_the_run(branch, capsys):
    view = {"number": 7, "headRefOid": branch.head, "isDraft": True, "url": "https://github.com/acme/app/pull/7"}
    moved = {**view, "headRefOid": "b" * 40}
    branch.answers["gh pr view"] = [(0, json.dumps(view)), (0, json.dumps(moved))]
    assert branch.run(ready=True) == 1
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in branch.commands)
    out = capsys.readouterr()
    assert gate(receipt_line(out.out), branch.head) == "passed"  # the receipt still holds for the head it ran
    assert "b" * 40 in out.err


def test_a_remote_run_that_never_reported_a_result_prints_no_receipt(branch, capsys):
    # scripts/remote.py (TICO_HEAVY_REMOTE=1): 75 never dispatched (an unpushed head), 76 no result. Neither is a test
    # failure, and a failed receipt would block this head for good.
    for code in (75, 76):
        branch.commands.clear()
        branch.answers["pytest"] = (code, "")
        assert branch.run() == 2
        out = capsys.readouterr()
        assert not test_receipts.SHA.search(out.out) and gate(out.out, branch.head) in ("missing", "unrecognised")


def test_ready_after_a_failure_leaves_the_draft_a_draft(branch):
    view = {"number": 7, "headRefOid": branch.head, "isDraft": True, "url": "https://github.com/acme/app/pull/7"}
    branch.answers["gh pr view"] = (0, json.dumps(view))
    branch.answers["pytest"] = (1, "")
    assert branch.run(ready=True) == 1
    assert not any(c[:3] == ["gh", "pr", "ready"] for c in branch.commands)


def test_the_command_line_runs_local_without_the_ci_only_plan_guard(monkeypatch):
    calls = []
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("TICO_PLAN_LOCAL", raising=False)
    monkeypatch.setattr(checks, "local", lambda **kwargs: calls.append(kwargs) or 0)
    monkeypatch.setattr("sys.argv", ["pr_checks.py", "local", "--base", "origin/main", "--jobs", "3", "--ready"])
    assert checks.main() == 0
    assert calls == [{"base": "origin/main", "jobs": 3, "ready": True, "full": False}]


def junit(*skips):
    cases = "".join(
        f'<testcase classname="t" name="n{i}">'
        + (f'<skipped type="{kind}" message="m"/>' if kind else "")
        + "</testcase>"
        for i, kind in enumerate(skips)
    )
    return f'<?xml version="1.0"?><testsuites><testsuite name="pytest">{cases}</testsuite></testsuites>'


def test_a_suite_whose_only_tests_are_xfail_failures_passes_but_an_all_skipped_one_does_not(tmp_path, monkeypatch):
    """pr_checks.run fails a Python suite that skipped every test. An xfail test that failed ran: JUnit writes it as a
    skipped element too, and it must not make the suite fail."""
    plan = {"matrix": {"include": [{"suite": "python-1", "files": ["fixture_tests/test_x.py"]}]}}
    (tmp_path / "fixture_tests").mkdir(parents=True)
    (tmp_path / "fixture_tests/test_x.py").touch()
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    report = {}

    def fake(command, **kw):
        (tmp_path / "ci-results/python-1.xml").write_text(report["xml"])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(checks.subprocess, "run", fake)
    report["xml"] = junit("pytest.xfail")
    assert checks.run(tmp_path / "plan.json", "python-1", root=tmp_path, retry=True) == 0
    report["xml"] = junit("pytest.skip", None)
    assert checks.run(tmp_path / "plan.json", "python-1", root=tmp_path, retry=True) == 0
    report["xml"] = junit("pytest.skip", "pytest.skip")
    with pytest.raises(RuntimeError, match="skip every test"):
        checks.run(tmp_path / "plan.json", "python-1", root=tmp_path, retry=True)


def test_the_queue_and_pr_suites_pass_the_flag_and_release_validation_never_does(tmp_path, monkeypatch, capsys):
    plan = {"matrix": {"include": [{"suite": "python-1", "files": ["fixture_tests/test_x.py"]}]}}
    (tmp_path / "fixture_tests").mkdir(parents=True)
    (tmp_path / "fixture_tests/test_x.py").touch()
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    calls = []
    monkeypatch.setattr(
        checks.subprocess, "run", lambda command, **kw: calls.append(command) or SimpleNamespace(returncode=1)
    )
    assert checks.run(tmp_path / "plan.json", "python-1", root=tmp_path) == 1
    assert len(calls) == 1  # the release gate's incremental VMs call run() without a retry
    assert checks.run(tmp_path / "plan.json", "python-1", root=tmp_path, retry=True) == 1
    assert calls[-1][-1] == "fixture_tests/test_x.py"
    # The job log names the files a leg ran: the pass evidence detection needs for a test in it.
    assert flake_detect.test_files(capsys.readouterr().out) == ["fixture_tests/test_x.py"]
    workflows = ROOT / ".github/workflows"
    tests = yaml.safe_load((workflows / "pr-checks.yml").read_text())["jobs"]["tests"]
    step = next(s for s in tests["steps"] if s.get("name") == "Run selected tests")
    assert "scripts/pr_checks.py run --retry" in step["run"]
    for name in ("ci.yml", "release.yml", "hotfix.yml", "train.yml"):
        assert not re.search(r"pr_checks\.py run\b[^\n]*--retry", (workflows / name).read_text()), name


@pytest.fixture
def python_retry_leg(tmp_path, monkeypatch):
    test_file = "backend/tests/test_x.py"
    source(tmp_path, test_file, "")
    monkeypatch.delenv("BASE_SHA", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(checks.subprocess, "check_output", lambda *args, **kwargs: "a" * 40 + "\n")

    def run(
        first,
        retry=None,
        *,
        retrying=True,
        suite="python-1",
        first_status=1,
        retry_status=0,
        base=None,
        base_status=1,
        base_file_exists=True,
        **extra,
    ):
        plan = {"matrix": {"include": [{"suite": suite, "files": [test_file]}]}, **extra}
        target = tmp_path / "plan.json"
        target.write_text(json.dumps(plan))
        calls = []

        def fake(command, cwd, env=None, *, check=False, timeout=None):
            calls.append((command, env))
            if command[0] == "git":
                assert cwd == tmp_path and check
                if command[1] == "cat-file" and not base_file_exists:
                    raise subprocess.CalledProcessError(1, command)
                return SimpleNamespace(returncode=0)
            report = next(arg.split("=", 1)[1] for arg in command if arg.startswith("--junitxml="))
            if report.endswith("-base.xml"):
                assert timeout == 300 and cwd != tmp_path and Path(report).is_absolute()
                if base_status is None:
                    raise subprocess.TimeoutExpired(command, timeout)
                xml, status = base, base_status
            elif report.endswith("-retry.xml"):
                xml, status = retry, retry_status
            else:
                xml, status = first, first_status
            if xml is not None:
                (cwd / report).write_text(xml)
            return SimpleNamespace(returncode=status)

        monkeypatch.setattr(checks.subprocess, "run", fake)
        return checks.run(target, suite, root=tmp_path, retry=retrying), calls

    return run


def retry_junit(*cases):
    return (
        "<testsuite>"
        + "".join(
            f'<testcase classname="backend.tests.test_x" name="{name}">{outcome}</testcase>' for name, outcome in cases
        )
        + "</testsuite>"
    )


def test_a_python_retry_passes_only_the_failed_ids_and_preserves_the_first_report_and_coverage(
    python_retry_leg, tmp_path, monkeypatch, capsys
):
    from scripts import diff_coverage

    results = tmp_path / "ci-results"
    first = retry_junit(("test_ok", ""), ("test_a[case one]", "<failure/>"), ("test_b", "<error/>"))
    retry = retry_junit(("test_a[case one]", ""), ("test_b", ""))
    extracted = []

    def extract(plan, data, out):
        assert (results / "python-1.xml").read_text() == first
        assert not (results / "python-1-retry.xml").exists()
        extracted.append((data, out))

    monkeypatch.setattr(diff_coverage, "extract", extract)
    status, ((initial, env), (again, retry_env)) = python_retry_leg(
        first, retry, coverage={"lines": {"backend/example.py": [1]}}
    )
    assert status == 0
    assert "--cov=backend" in initial and env["COVERAGE_FILE"] == str(results / "coverage-python-1.data")
    assert extracted == [(results / "coverage-python-1.data", results / "coverage-python-1.json")]
    assert "-n" in again and again[again.index("-n") + 1] == "0"
    assert set(checks.PYTEST_FLAGS) <= set(again)
    assert not any(arg.startswith("--cov") for arg in again) and retry_env is None
    assert again[-2:] == ["backend/tests/test_x.py::test_a[case one]", "backend/tests/test_x.py::test_b"]
    assert (results / "python-1.xml").read_text() == first
    assert (results / "python-1-retry.xml").read_text() == retry
    assert json.loads((results / "flaky-python-1.json").read_text()) == {
        "suite": "python-1",
        "tests": again[-2:],
        "commit": "a" * 40,
    }
    log = capsys.readouterr().out
    for test in again[-2:]:
        assert f"Flaky (failed, then passed on retry): {test}" in log.splitlines()


def test_a_python_retry_that_still_fails_names_the_remaining_test_and_leaves_no_flake(
    python_retry_leg, tmp_path, monkeypatch, capsys
):
    first = retry_junit(("test_a", "<failure/>"), ("test_b", "<failure/>"))
    retry = retry_junit(("test_a", ""), ("test_b", '<failure message="assert False"/>'))
    status, calls = python_retry_leg(first, retry, retry_status=1)
    assert status == 1 and len(calls) == 2
    assert not list((tmp_path / "ci-results").glob("flaky-*.json"))
    capsys.readouterr()
    monkeypatch.setattr("sys.argv", ["pr_checks.py", "failed", str(tmp_path / "ci-results")])
    assert checks.main() == 0
    assert capsys.readouterr().out.strip() == "test_x.py::test_b"


def test_a_python_leg_passes_when_the_base_matches_and_records_a_flaky_retry_pass(
    python_retry_leg, tmp_path, monkeypatch, capsys
):
    base_sha = "b" * 40
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("BASE_SHA", base_sha)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    failure = ("test_a", '<failure message="bad  value at 0x7fa100&#10;head detail"/>')
    first = retry_junit(failure, ("test_b", "<failure/>"))
    retry = retry_junit(failure, ("test_b", ""))
    base = retry_junit(("test_a", '<error message="bad value at 0x7fa200&#10;base detail"/>'))
    status, calls = python_retry_leg(first, retry, retry_status=1, base=base)
    assert status == 0
    cat, add, test, remove = [command for command, _ in calls[2:]]
    worktree = add[-2]
    test_id = "backend/tests/test_x.py::test_a"
    results = tmp_path / "ci-results"
    assert cat == ["git", "cat-file", "-e", f"{base_sha}:backend/tests/test_x.py"]
    assert add == ["git", "worktree", "add", "--detach", worktree, base_sha]
    assert remove == ["git", "worktree", "remove", "--force", worktree]
    assert test == [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-n",
        "0",
        *checks.PYTEST_FLAGS,
        "-o",
        "junit_family=xunit1",
        f"--junitxml={(results / 'python-1-base.xml').resolve()}",
        test_id,
    ]
    assert (results / "python-1-base.xml").read_text() == base
    assert json.loads((results / "base-broken-python-1.json").read_text()) == {
        "suite": "python-1",
        "tests": [test_id],
        "base": base_sha,
        "commit": "a" * 40,
    }
    assert json.loads((results / "flaky-python-1.json").read_text())["tests"] == ["backend/tests/test_x.py::test_b"]
    warning = (
        f"{test_id} fails the same way on {base_sha[:10]}; this change did not break it. "
        "Release validation and main-red track the fix."
    )
    assert f"::warning title=Already failing underneath this change::{warning}" in capsys.readouterr().out.splitlines()
    assert summary.read_text() == warning + "\n"


@pytest.mark.parametrize("base_outcome, base_status", [("", 0), ('<failure message="wrong value"/>', 1)])
def test_a_python_leg_stays_red_when_the_base_does_not_match(
    python_retry_leg, tmp_path, monkeypatch, base_outcome, base_status
):
    monkeypatch.setenv("BASE_SHA", "b" * 40)
    head = retry_junit(("test_a", '<failure message="assert False"/>'))
    base = retry_junit(("test_a", base_outcome))
    status, calls = python_retry_leg(head, head, retry_status=1, base=base, base_status=base_status)
    assert status == 1 and len(calls) == 6
    assert not (tmp_path / "ci-results/base-broken-python-1.json").exists()


def test_a_missing_test_file_on_the_base_stops_before_worktree_add(python_retry_leg, monkeypatch):
    monkeypatch.setenv("BASE_SHA", "b" * 40)
    head = retry_junit(("test_a", '<failure message="assert False"/>'))
    status, calls = python_retry_leg(head, head, retry_status=1, base_file_exists=False)
    assert status == 1 and len(calls) == 3
    assert calls[-1][0][:3] == ["git", "cat-file", "-e"]


def test_a_base_missing_from_a_one_commit_checkout_is_fetched_before_it_is_read(python_retry_leg, monkeypatch):
    base_sha = "b" * 40
    monkeypatch.setenv("BASE_SHA", base_sha)

    def output(command, *args, **kwargs):
        if command[:2] == ["git", "rev-parse"] and "--verify" in command:
            raise subprocess.CalledProcessError(1, command)
        return "a" * 40 + "\n"

    monkeypatch.setattr(checks.subprocess, "check_output", output)
    head = retry_junit(("test_a", '<failure message="assert False"/>'))
    status, calls = python_retry_leg(head, head, retry_status=1, base=head)
    assert status == 0
    fetch, cat = calls[2][0], calls[3][0]
    assert fetch == ["git", "fetch", "--no-tags", "--depth=1", "origin", base_sha]
    assert cat[:3] == ["git", "cat-file", "-e"]


@pytest.mark.parametrize("base_sha", ["a" * 40, "z" * 40])
def test_an_equal_or_invalid_base_does_not_run_base_tests(python_retry_leg, monkeypatch, base_sha):
    monkeypatch.setenv("BASE_SHA", base_sha)
    head = retry_junit(("test_a", '<failure message="assert False"/>'))
    status, calls = python_retry_leg(head, head, retry_status=1)
    assert status == 1 and len(calls) == 2


def test_a_base_timeout_removes_the_worktree_and_keeps_the_leg_red(python_retry_leg, monkeypatch):
    monkeypatch.setenv("BASE_SHA", "b" * 40)
    head = retry_junit(("test_a", '<failure message="assert False"/>'))
    status, calls = python_retry_leg(head, head, retry_status=1, base_status=None)
    assert status == 1 and len(calls) == 6
    worktree = calls[3][0][-2]
    assert calls[-1][0] == ["git", "worktree", "remove", "--force", worktree]


def test_a_python_retry_that_skips_a_failed_test_leaves_the_leg_red(python_retry_leg, tmp_path):
    first = retry_junit(("test_a", "<failure/>"), ("test_b", "<failure/>"))
    retry = retry_junit(("test_a", ""), ("test_b", "<skipped/>"))
    status, calls = python_retry_leg(first, retry)
    assert status == 1 and len(calls) == 2
    assert not list((tmp_path / "ci-results").glob("flaky-*.json"))


def test_a_python_leg_with_more_than_five_failures_does_not_retry(python_retry_leg):
    first = retry_junit(*[(f"test_{n}", "<failure/>") for n in range(flake_detect.MAX_FAILURES_PER_JOB + 1)])
    status, calls = python_retry_leg(first)
    assert status == 1 and len(calls) == 1


def test_release_contracts_and_conformance_keep_the_first_failure_without_a_retry(python_retry_leg, monkeypatch):
    monkeypatch.setenv("BASE_SHA", "b" * 40)
    first = retry_junit(("test_a", '<failure message="assert False"/>'))
    for suite, enabled in (("python-1", False), ("contracts-1", True), ("conformance", True)):
        status, calls = python_retry_leg(first, suite=suite, retrying=enabled)
        assert status == 1 and len(calls) == 1


@pytest.mark.parametrize(
    "report",
    [None, "<testsuite", '<testsuite><testcase name="backend/tests/test_x.py"><error/></testcase></testsuite>'],
)
def test_a_python_leg_without_a_report_of_failed_test_ids_does_not_retry(python_retry_leg, report):
    status, calls = python_retry_leg(report)
    assert status == 1 and len(calls) == 1


def test_the_flaky_command_combines_leg_reports_and_only_the_queue_uploads_them(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["pr_checks.py", "flaky"])
    output = tmp_path / "flaky.json"
    assert checks.main() == 0 and not output.exists()
    reports = [
        {"suite": "contracts", "tests": ["backend/tests/test_e2e_mcp.py::test_b"], "commit": "b" * 40},
        {"suite": "python-1", "tests": ["backend/tests/test_x.py::test_a"], "commit": "b" * 40},
    ]
    for report in reports:
        source(tmp_path, f"ci-results/flaky-{report['suite']}.json", json.dumps(report))
    assert checks.main() == 0
    assert json.loads(output.read_text()) == reports

    jobs = workflow_jobs()["jobs"]
    leg_upload = next(
        s for s in jobs["tests"]["steps"] if s.get("with", {}).get("name") == "results-${{ matrix.suite }}"
    )
    assert leg_upload["with"]["path"] == "ci-results/*" and "always()" in leg_upload["if"]
    timings = jobs["timings"]
    assert "github.event_name == 'merge_group'" in timings["if"]
    download, collect, upload = (
        next(i for i, s in enumerate(timings["steps"]) if s.get("with", {}).get("pattern") == "results-*"),
        next(i for i, s in enumerate(timings["steps"]) if s.get("run") == "python3 scripts/pr_checks.py flaky"),
        next(i for i, s in enumerate(timings["steps"]) if s.get("with", {}).get("name") == "queue-flaky"),
    )
    assert download < collect < upload
    assert timings["steps"][download]["with"]["merge-multiple"] is True
    assert timings["steps"][collect]["continue-on-error"] and timings["steps"][upload]["continue-on-error"]
    assert timings["steps"][upload]["with"] == {
        "name": "queue-flaky",
        "path": "flaky.json",
        "retention-days": 14,
        "if-no-files-found": "ignore",
    }


def light_tree(root):
    """leaf <- helper <- outer, each with its own test, and the Caddy entry point runs the helper, so each check sits a
    known number of levels from a change to leaf."""
    source(root, "backend/__init__.py", "")
    source(root, "backend/leaf.py", "LEAF = 1\n")
    source(root, "backend/helper.py", "from backend.leaf import LEAF\n")
    source(root, "backend/outer.py", "from backend.helper import LEAF\n")
    source(root, "backend/caddy_assets.py", "from backend.helper import LEAF\n")
    source(root, "backend/tests/test_leaf.py", "from backend.leaf import LEAF\ndef test_x(): pass\n")
    source(root, "backend/tests/test_helper.py", "from backend.helper import LEAF\ndef test_x(): pass\n")
    source(root, "backend/tests/test_outer.py", "from backend.outer import LEAF\ndef test_x(): pass\n")
    smoke_tree(root)


def test_a_light_pull_request_runs_the_tests_a_change_reaches_directly_and_the_smoke_set(tmp_path):
    light_tree(tmp_path)
    smoke_tests = checks.smoke(tmp_path)
    full = checks.selection(["backend/leaf.py"], root=tmp_path)
    reached = {"backend/tests/test_leaf.py", "backend/tests/test_helper.py", "backend/tests/test_outer.py"}
    assert reached <= set(full["python"]) and full["caddy"]
    light = checks.narrow(full, ["backend/leaf.py"], "pull_request", root=tmp_path)
    # Only the test that imports leaf itself, and the smoke set because the plan dropped two; never more than the full
    # selection and the smoke set.
    assert set(light["python"]) == {"backend/tests/test_leaf.py"} | set(smoke_tests)
    assert set(light["python"]) <= set(full["python"]) | set(smoke_tests)
    record = light["narrow"]
    assert record["left_transitive"] == ["backend/tests/test_helper.py", "backend/tests/test_outer.py"]
    assert record["tier"]["backend/tests/test_leaf.py"] == 2 and {record["tier"][t] for t in smoke_tests} == {1}
    # The Caddy job reaches leaf only through another file: left for the queue.
    assert not light["caddy"]
    # One level nearer, it runs: helper is run by the Caddy entry point.
    helper = checks.narrow(
        checks.selection(["backend/helper.py"], root=tmp_path),
        ["backend/helper.py"],
        "pull_request",
        root=tmp_path,
    )
    assert helper["caddy"] and "backend/tests/test_helper.py" in helper["python"]
    # A changed test file is tier 0. A change that drops nothing by depth carries the smoke set only for the cap: prepare
    # removes it when the cap drops nothing too.
    name = "backend/tests/test_outer.py"
    own = checks.narrow(checks.selection([name], root=tmp_path), [name], "pull_request", root=tmp_path)
    assert set(own["python"]) == {name} | set(smoke_tests) and own["narrow"]["tier"][name] == 0
    assert not own["narrow"]["smoke"] and own["narrow"]["smoke_unless_capped"] == sorted(smoke_tests)
    # The selection is the same for both events (release validation's incremental runs use it too); main passes as is.
    assert checks.selection(["backend/leaf.py"], "merge_group", root=tmp_path) == full
    main = checks.selection(["backend/leaf.py"], "push", root=tmp_path)
    assert checks.narrow(main, ["backend/leaf.py"], "push", root=tmp_path) is main
    # An empty diff is uncertain: its smoke-set plan passes unchanged.
    empty = checks.selection([], root=tmp_path)
    assert checks.narrow(empty, [], "pull_request", root=tmp_path) is empty


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
def test_a_migration_change_runs_the_upgrade_tests_even_in_a_light_plan(event, repo_map):
    # Nov 12: #3469 added a migration with an index on tasks.private. Its light plan kept only the tests one step from
    # the file, not test_task_privacy.py's legacy upgrade tests, and the release check found the crash instead.
    migration = "backend/migrations/20261112080000_needs_you_per_person.py"
    for changed in ([migration], ["backend/migrations/__init__.py"]):
        picked = checks.selection(changed, event, graph=repo_map, added=changed[:1] if changed == [migration] else [])
        light = checks.narrow(picked, changed, event, added=[], graph=repo_map)
        assert set(checks.UPGRADE_TESTS) <= set(light["python"]), changed
        assert all(light["narrow"]["tier"][t] == 0 for t in checks.UPGRADE_TESTS), changed
    # Another change keeps its own plan: the upgrade tests it reaches are not lifted to always run.
    other = ["backend/health.py"]
    tier = checks.narrow(checks.selection(other, event, graph=repo_map), other, event, graph=repo_map)["narrow"]["tier"]
    assert not any(tier.get(t) == 0 for t in checks.UPGRADE_TESTS)


def light_plan(changed, event, repo_map, added):
    picked = checks.selection(changed, event, graph=repo_map, added=added)
    return checks.narrow(picked, changed, event, added=added, graph=repo_map)


@pytest.mark.parametrize(
    ("changed", "test"),
    [
        ("backend/threads.py", "backend/tests/test_sql_parity.py"),
        ("templates/catalog/example/card.yaml", "clients/tests/test_catalog.py"),
    ],
)
def test_light_plans_keep_checks_with_an_explicit_input_link(tmp_path, changed, test):
    smoke_tree(tmp_path)
    for path in (changed, test, "backend/other.py"):
        source(tmp_path, path, "")
    graph = checks.DependencyMap(tmp_path)

    def selected(path, event):
        picked = checks.selection([path], event, root=tmp_path, graph=graph)
        return checks.narrow(picked, [path], event, root=tmp_path, graph=graph)

    for event in checks.NARROW:
        assert test in selected(changed, event)["python"]
        assert test not in selected("backend/other.py", event)["python"]


@pytest.mark.parametrize("changed", ["backend/thread_record.py", "backend/thread_post.py", "backend/thread_create.py"])
def test_an_edit_to_a_threads_split_module_keeps_the_tests_an_edit_to_threads_ran(changed, repo_map):
    # M-3b moved threads.py's write path and thread creation into these modules. threads.py is a hub the map stops at,
    # so without explicit links an edit here dropped delivery from the queue and SQL parity from both plans, and an
    # edit to thread_create.py dropped Gmail watch, which builds its root with threads._insert_thread.
    queue = set(light_plan([changed], "merge_group", repo_map, added=[])["python"])
    assert {"backend/tests/test_threads_delivery.py", "backend/tests/test_sql_parity.py"} <= queue
    for event in checks.NARROW:
        plan = set(light_plan([changed], event, repo_map, added=[])["python"])
        assert "backend/tests/test_sql_parity.py" in plan, event
        if changed == "backend/thread_create.py":
            assert "backend/tests/test_gmail_watch.py" in plan, event


@pytest.mark.parametrize(
    "changed",
    ["backend/models_base.py", "backend/models_tasks.py", "backend/models_goals.py", "backend/models_team.py"],
)
def test_an_edit_to_a_models_split_module_keeps_the_tests_an_edit_to_models_ran(changed, repo_map):
    # M-9a moved models.py's task, goal and team requests (and the Contract base) into sibling modules that models.py
    # re-exports. Every caller imports them through models.py, so without the link an edit to TaskCreate's new home
    # reached 22 tests on a pull request (models.py: 49) and 64 in the queue (models.py: 488).
    facade = "backend/models.py"
    assert facade in repo_map.run_by[changed]  # models.py imports it
    for event in checks.NARROW:
        before = light_plan([facade], event, repo_map, added=[])
        after = light_plan([changed], event, repo_map, added=[])
        assert set(after["python"]) == set(before["python"]), event
        assert after["narrow"]["left_transitive"] == before["narrow"]["left_transitive"], event


@pytest.mark.parametrize(
    "changed", ["backend/views_machines.py", "backend/views_conversations.py", "backend/views_needs.py"]
)
def test_an_edit_to_a_views_split_module_runs_every_test_an_edit_to_views_runs(changed, repo_map):
    # M-8a moved views.py's computers, chat runs and Needs you into these modules. views.py is a hub the map stops at,
    # so an edit here selected about half the pull request plan and a quarter of the queue plan an edit to that code
    # ran before the split (review round 2 compared them): Health and the chat snapshot's privacy test among the lost.
    for event in checks.NARROW:
        before = set(light_plan(["backend/views.py"], event, repo_map, added=[])["python"])
        after = set(light_plan([changed], event, repo_map, added=[])["python"])
        assert before - after == set(), event
    pull_request = set(light_plan([changed], "pull_request", repo_map, added=[])["python"])
    assert (
        "backend/tests/test_task_privacy_reads.py" in pull_request
    )  # the snapshot leaves a private task's message out
    if changed == "backend/views_machines.py":
        assert "backend/tests/test_health.py" in pull_request  # Health lists what operation_issues builds


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
def test_a_cli_command_change_runs_the_cli_spec_test_even_in_a_light_plan(event, repo_map):
    # Nov 13: #3598 added `tico growth source push src_1 --file signups.csv` in clients/commands/strategy.py; its light
    # plan never ran test_cli_spec.py, which parses every example, and main went red (fixed by #3684).
    changed = ["clients/commands/strategy.py", "backend/growth.py"]
    light = light_plan(changed, event, repo_map, added=[])
    assert checks.CLI_SPEC in light["python"] and light["narrow"]["tier"][checks.CLI_SPEC] == 0
    assert checks.CLI_SPEC in light["guards"] and (ROOT / checks.CLI_SPEC).is_file()
    assert checks.CLI_SPEC not in light_plan(["backend/growth.py"], event, repo_map, added=[])["guards"]


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
def test_a_cli_command_change_runs_the_frozen_command_lines_even_in_a_light_plan(event, repo_map):
    # Nov 18: #3798 added `advice` to `tico computer performance` in clients/commands/computers.py; its plan never ran
    # test_cli_fixtures.py, whose cases are argv lists in JSON, and release validation for v0.6.66 went red (#4303).
    changed = ["clients/commands/computers.py", "backend/performance.py"]
    light = light_plan(changed, event, repo_map, added=[])
    assert checks.CLI_FIXTURES in light["python"] and light["narrow"]["tier"][checks.CLI_FIXTURES] == 0
    assert checks.CLI_FIXTURES in light["guards"] and (ROOT / checks.CLI_FIXTURES).is_file()
    assert checks.CLI_FIXTURES not in light_plan(["backend/performance.py"], event, repo_map, added=[])["guards"]


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
def test_a_backend_module_change_runs_the_runner_wire_contract_and_the_api_goldens(event, repo_map):
    # Nov 24: #5148 took a field out of served messages (backend/hubdb.py message_view, task_privacy.py, events.py); its
    # pull request plan never ran test_runner_wire_contract.py, and the queue group's run ejected it on the shape check
    # of contracts/runner/fixtures/*.json.
    served = (
        ["backend/hubdb.py"],
        ["backend/task_privacy.py", "backend/events.py"],
        ["backend/api_answers/contacts.py"],
    )
    for changed in served:
        light = light_plan(changed, event, repo_map, added=[])
        assert checks.WIRE_CONTRACT in light["guards"] and (ROOT / checks.WIRE_CONTRACT).is_file(), changed
        # Tier 0: the time cap never leaves it out.
        assert checks.WIRE_CONTRACT in light["python"] and light["narrow"]["tier"][checks.WIRE_CONTRACT] == 0, changed
        # The API goldens run in the contracts job, which any backend change turns on.
        assert light["contracts"] and "e2e/tests/test_contract.py" in checks.contract_files(light["sweeps"]), changed
    # A test, or a file outside backend/, is not a module that serves anything.
    for changed in (["backend/tests/test_auth.py"], ["clients/commands/strategy.py"], ["docs/releasing.md"]):
        assert checks.WIRE_CONTRACT not in light_plan(changed, event, repo_map, added=[]).get("guards", []), changed


RELEASE_WORKFLOW_TEST = "scripts/tests/test_release_workflow.py"


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
def test_a_workflow_change_runs_the_script_tests_that_name_it_slow_tests_included(event, repo_map):
    # Nov 19: #4672's review fix 15cc674d changed release.yml (all three Electron feeds); test_release_workflow.py was in
    # the plan but its feed tests are slow, so none ran, and release validation failed three of them (#4683). Rule 11.
    changed = [".github/workflows/release.yml"]
    light = light_plan(changed, event, repo_map, added=[])
    assert RELEASE_WORKFLOW_TEST in light["python"] and light["narrow"]["tier"][RELEASE_WORKFLOW_TEST] == 0
    assert RELEASE_WORKFLOW_TEST in light["guards"] and RELEASE_WORKFLOW_TEST in light["sweeps"]
    assert light["contracts"] and RELEASE_WORKFLOW_TEST in checks.contract_files(light["sweeps"])
    # Only the script tests that name the workflow, and of those only the ones with a slow test, turn on.
    assert set(light["sweeps"]) <= {t for t in repo_map.named_by(changed[0]) if t.startswith(checks.SCRIPT_TESTS)}
    assert all(checks.slow_tests(repo_map.parse(t)) for t in light["sweeps"])
    assert "rule 11" in light["reason"]
    # A gone workflow does the same; a change to some other script turns nothing on.
    assert RELEASE_WORKFLOW_TEST in light_plan([".github/workflows/train.yml"], event, repo_map, added=[])["sweeps"]
    assert light_plan(["scripts/diff_facts.py"], event, repo_map, added=[])["sweeps"] == []


def test_a_large_deletion_runs_every_script_test_slow_tests_included(repo_map):
    # Nov 19: d2f26f0d deleted ui/ (1,271 files); test_pr_checks.py's install test and test_replay_red_main.py's replay,
    # both slow, still expected ui/ and failed at release (#4679, 3035ce8b). Rule 12.
    every = checks.script_tests(ROOT)
    slow = checks.with_slow(every, ROOT, repo_map)
    assert {"scripts/tests/test_pr_checks.py", RELEASE_WORKFLOW_TEST} <= slow
    for changed in (
        ["ui/package.json"],  # a top-level folder that is gone
        [f"scripts/gone_{i}.py" for i in range(checks.LARGE_DELETION + 1)],  # more than LARGE_DELETION gone files
    ):
        for event in checks.NARROW:
            light = light_plan(changed, event, repo_map, added=[])
            assert set(every) <= set(light["guards"]), event
            assert slow <= set(light["sweeps"]) and light["contracts"], event
            assert "rule 12" in light["reason"]
    # Owned data and unread files count too, though their own rules return before the dependency map (review of #4721).
    for changed in (
        [f"baselines/gone_{i}.json" for i in range(checks.LARGE_DELETION + 1)],
        [f"docs/images/gone_{i}.png" for i in range(checks.LARGE_DELETION + 1)],
        ["gone_folder/notes.md", "baselines/gone.json"],
    ):
        picked = checks.selection(changed, "pull_request", graph=repo_map, added=[])
        assert set(every) <= set(picked["guards"]) and slow <= set(picked["sweeps"]), changed[0]
        assert "rule 12" in picked["reason"]
    # A few gone owned files stay with their owners' tests.
    owned = checks.selection(["baselines/gone.json"], "pull_request", graph=repo_map, added=[])
    assert owned["sweeps"] == [] and "rule 12" not in owned["reason"]
    # A few gone files in a folder that is still there are rule 1's, not rule 12's.
    few = light_plan([f"scripts/gone_{i}.py" for i in range(3)], "pull_request", repo_map, added=[])
    assert few["sweeps"] == [] and "rule 12" not in few["reason"]


def test_slow_tests_reads_the_mark_on_a_test_or_its_module():
    assert checks.slow_tests(
        ast.parse("""
import pytest
@pytest.mark.slow
def test_marked(): pass
@pytest.mark.slow
@pytest.mark.parametrize("x", [1])
def test_marked_too(x): pass
def test_plain(): pass
def helper(): pass
""")
    ) == {"test_marked", "test_marked_too"}
    assert checks.slow_tests(ast.parse("import pytest\npytestmark = [pytest.mark.slow]\ndef test_a(): pass\n")) == {
        "test_a"
    }


def test_a_light_plan_caps_its_python_tests_by_priority_and_a_changed_test_always_runs():
    tier = {"changed.py": 0, "smoke.py": 1, "near_short.py": 2, "near_long.py": 2, "far.py": 3}
    seconds = {"changed.py": 50, "smoke.py": 20, "near_short.py": 10, "near_long.py": 40, "far.py": 5}
    # changed 50 + smoke 20 + near_short 10 = 80 of 85; near_long does not fit, and the shorter far file after it does.
    kept, left = checks.cap_tests(list(tier), tier, seconds, budget=85)
    assert kept == sorted(["changed.py", "smoke.py", "near_short.py", "far.py"]) and left == ["near_long.py"]
    # Past the budget a changed test file and the smoke set still run; what is left is listed in priority order.
    kept, left = checks.cap_tests(list(tier), tier, seconds, budget=10)
    assert kept == ["changed.py", "smoke.py"] and left == ["near_short.py", "near_long.py", "far.py"]
    # The budget is four VMs of the job target of four workers, setup excluded.
    assert checks.narrow_budget(4) == 4 * checks.WORKERS * (
        checks.NARROW_SHARD_SECONDS - checks.SETUP_SECONDS["python"]
    )


@pytest.mark.parametrize(
    ("changed", "reader"),
    [
        ("backend/leaf.py", "from backend import leaf\ndef test_x(): pass\n"),
        (
            "backend/data/input.json",
            'from pathlib import Path\ndef test_x(name): (Path("backend/data") / name).read_text()\n',
        ),
    ],
)
def test_the_budget_keeps_a_specific_dependency_ahead_of_a_broad_read(tmp_path, changed, reader):
    smoke_tree(tmp_path)
    linked = "backend/tests/test_linked.py"
    broad = "backend/tests/test_broad.py"
    source(tmp_path, changed, "")
    source(tmp_path, linked, reader)
    source(tmp_path, broad, "import subprocess\ndef test_x(): subprocess.run(['git', 'ls-files'])\n")
    graph = checks.DependencyMap(tmp_path)
    picked = checks.selection([changed], root=tmp_path, graph=graph)
    light = checks.narrow(picked, [changed], "pull_request", root=tmp_path, graph=graph)
    assert {broad, linked} <= set(light["python"])
    kept, left = checks.cap_tests([broad, linked], light["narrow"]["tier"], {broad: 1, linked: 10}, budget=10)
    assert kept == [linked] and left == [broad]


def test_an_edit_behind_a_hub_runs_the_hubs_tests_that_use_a_name_it_defines(tmp_path, monkeypatch):
    # M-2a/M-2b split execution.py (68 direct tests, a hub) into modules it binds names from. The map stops at a hub, so
    # an edit to execution_machines.py selected none of the tests that call its functions through execution.py.
    smoke_tree(tmp_path)
    monkeypatch.setattr(checks, "HUB_TEST_USERS", 1)
    source(tmp_path, "backend/__init__.py", "")
    source(tmp_path, "backend/split_part.py", "def waking(): pass\ndef sleeping(): pass\n")
    source(tmp_path, "backend/other_part.py", "def unrelated(): pass\n")
    source(
        tmp_path,
        "backend/facade.py",
        "from backend import split_part as _part, other_part\n"
        "from backend.split_part import sleeping as _sleeping\n"
        "waking = _part.waking\n"
        "class Api:\n    waking = staticmethod(_part.waking)\n    renamed = staticmethod(_sleeping)\n",
    )
    calls = "backend/tests/test_calls_it.py"
    aliased = "backend/tests/test_imports_it_aliased.py"
    renamed = "backend/tests/test_calls_the_renamed.py"
    patches = "backend/tests/test_patches_it.py"
    neither = "backend/tests/test_neither.py"
    source(tmp_path, calls, "from backend import facade\ndef test_x(): facade.Api().waking()\n")
    source(tmp_path, aliased, "from backend.facade import waking as wake\ndef test_x(): wake()\n")
    # A direct import the facade rebinds in a class body under another name.
    source(tmp_path, renamed, "from backend import facade\ndef test_x(): facade.Api.renamed()\n")
    # A monkeypatch target names the facade's re-export, not the split module (the module scanner links that itself).
    source(tmp_path, patches, "from backend import facade\ndef test_x(m): m.setattr('backend.facade.Api.renamed', 1)\n")
    source(tmp_path, neither, "from backend import facade\ndef test_x(): facade.Api()\n")
    graph = checks.DependencyMap(tmp_path)

    def selected(path, event):
        picked = checks.selection([path], event, root=tmp_path, graph=graph)
        return checks.narrow(picked, [path], event, root=tmp_path, graph=graph)

    for event in checks.NARROW:
        plan = selected("backend/split_part.py", event)
        assert {calls, aliased, renamed, patches} <= set(plan["python"]), event
        assert neither not in plan["python"], event
        assert plan["narrow"]["tier"][calls] < plan["narrow"]["tier"].get(neither, 99), event
        # A module none of whose names a test uses adds no test through the hub.
        assert not {calls, aliased, renamed, patches, neither} & set(
            selected("backend/other_part.py", event)["python"]
        ), event


@pytest.mark.parametrize(
    ("changed", "tests"),
    [
        (
            "backend/execution_machines.py",
            {"test_cloud_machines_shared.py", "test_cloud_machines_replace.py", "test_manage_enrollment.py"},
        ),
        ("backend/execution_inputs.py", {"test_inputs.py"}),
    ],
)
def test_an_edit_to_an_execution_split_module_runs_the_tests_that_use_its_functions(changed, tests, repo_map):
    # Before task 5017 an edit to either module reached only the repository-wide tests in both plans. Heartbeat runs
    # execution_machines' heartbeat through heartbeat.py, two levels out: the queue runs it, as for an edit to
    # execution.py itself.
    for event in checks.NARROW:
        plan = {Path(t).name for t in light_plan([changed], event, repo_map, added=[])["python"]}
        assert tests <= plan, (event, tests - plan)
    if changed == "backend/execution_machines.py":
        assert "backend/tests/test_heartbeat.py" in light_plan([changed], "merge_group", repo_map, added=[])["python"]


def test_the_queue_reaches_a_third_hop_only_for_the_named_hub_and_input(tmp_path, monkeypatch):
    smoke_tree(tmp_path)
    monkeypatch.setattr(checks, "HUB_TEST_USERS", 0)
    threads = "backend/threads.py"
    other = "backend/other.py"
    store_test = "backend/tests/test_store_path.py"
    sibling_test = "backend/tests/test_sibling_path.py"
    source(tmp_path, threads, "")
    source(tmp_path, other, "")
    source(tmp_path, "backend/bridge.py", "from backend import threads, other\n")
    for hub, test in (("store", store_test), ("sibling", sibling_test)):
        source(tmp_path, f"backend/{hub}.py", "from backend import bridge\n")
        source(tmp_path, test, f"from backend import {hub}\ndef test_x(): pass\n")
    graph = checks.DependencyMap(tmp_path)

    def selected(path, event):
        picked = checks.selection([path], event, root=tmp_path, graph=graph)
        return checks.narrow(picked, [path], event, root=tmp_path, graph=graph)["python"]

    group = selected(threads, "merge_group")
    assert store_test in group and sibling_test not in group
    assert store_test not in selected(other, "merge_group")
    assert store_test not in selected(threads, "pull_request")


def test_a_light_pull_request_plan_runs_at_most_four_python_vms_and_lists_what_it_left(tmp_path, monkeypatch):
    files = {f"backend/tests/test_{i:02}.py": 1 for i in range(40)}
    fake_collection(monkeypatch, lambda: Counter(files))
    monkeypatch.setattr(checks, "merge_parent", lambda base: base)
    monkeypatch.setattr(checks, "image_checks", lambda changed: None)
    monkeypatch.setattr(checks, "changed_files", lambda base, head="HEAD", only=None: [] if only else ["backend/x.py"])
    far = "backend/tests/test_far.py"
    # Ten minutes each; the depth drop has a time of its own.
    monkeypatch.setattr(checks, "committed_timings", lambda: dict.fromkeys(files, 600.0) | {far: 12.0})
    monkeypatch.setattr(checks, "DependencyMap", lambda root, workers=1: "graph")
    # The tier ranks by link kind as well as distance (#4093), so it is not the level: odd files are two levels away.
    levels = {name: 0 if name.endswith("_00.py") else 1 + int(name[-5:-3]) % 2 for name in files}

    def fake_selection(changed, event, base=None, added=None, graph=None, head="HEAD"):
        empty = {"caddy": False, "contracts": False, "conformance": False, "rust": []}
        return {**empty, "python": [*sorted(files), far], "reason": "measured", "uncertain": []}

    narrowed = []

    def fake_narrow(picked, changed, event, added=None, graph=None):
        narrowed.append((event, graph))
        tier = {name: 0 if name.endswith("_00.py") else 2 for name in files}
        record = {"event": event, "depth": 1, "shards": 4, "budget_seconds": checks.narrow_budget(4), "smoke": True}
        record["smoke_unless_capped"] = []
        record |= {"left_transitive": [far], "tier": tier, "level": levels}
        return {**picked, "python": sorted(files), "narrow": record}

    monkeypatch.setattr(checks, "selection", fake_selection)
    monkeypatch.setattr(checks, "narrow", fake_narrow)
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    plan = checks.prepare("pull_request", "base", tmp_path / "plan.json", light=True)
    assert narrowed == [("pull_request", "graph")]  # one map for the selection and the narrowing
    python = [job for job in plan["matrix"]["include"] if job["suite"].startswith("python-")]
    kept = sorted(sum((job["files"] for job in python), []))
    assert 1 <= len(python) <= 4
    assert len(kept) == int(checks.narrow_budget(4) // 600) and "backend/tests/test_00.py" in kept
    left = plan["narrow"]["left_over_budget"]
    assert sorted(left + kept) == sorted(files) and "tier" not in plan["narrow"] and "level" not in plan["narrow"]
    text = summary.read_text()
    assert all(f"`{name}`" in text for name in left) and f"`{far}`" in text and "merge queue group" in text
    # Each left file says why it did not run: past the depth, or within reach but over the time budget.
    dropped = {entry["file"]: entry for entry in plan["narrow"]["dropped"]}
    assert set(dropped) == {*left, far}
    assert dropped[far] == {"file": far, "reason": "depth", "level": None, "seconds": 12.0}
    assert all(dropped[name]["reason"] == "budget" and dropped[name]["level"] == levels[name] for name in left)
    assert {dropped[name]["level"] for name in left} == {1, 2} and all(dropped[name]["seconds"] == 600 for name in left)
    assert f"- `{far}`: reached only past level 1 (12 s)" in text
    two = next(name for name in left if levels[name] == 2)
    assert f"`{two}`: level 2 (600 s)" in text
    # Nearest cut tests first.
    budget = [entry["level"] for entry in plan["narrow"]["dropped"] if entry["reason"] == "budget"]
    assert budget == sorted(budget)
    # Without --light, or for main, nothing is narrowed: the full selection runs.
    narrowed.clear()
    for event, light in (("pull_request", False), ("push", True)):
        assert checks.prepare(event, "base", tmp_path / "plan.json", light=light).get("narrow") is None, event
    assert narrowed == []
    # A queue group plans light too, from its own base and head, with one map.
    checks.prepare("merge_group", "queue-base", tmp_path / "plan.json", head="queue-head", light=True)
    assert narrowed == [("merge_group", "graph")]


def test_a_queue_group_runs_the_tests_two_levels_from_a_change_and_keeps_its_other_jobs(tmp_path, monkeypatch):
    light_tree(tmp_path)
    smoke_tests = checks.smoke(tmp_path)
    full = checks.selection(["backend/leaf.py"], "merge_group", root=tmp_path)
    group = checks.narrow(full, ["backend/leaf.py"], "merge_group", root=tmp_path)
    # leaf's test (level 1) and helper's (level 2: it runs helper, which runs leaf); outer's is three levels away.
    assert set(group["python"]) == {"backend/tests/test_leaf.py", "backend/tests/test_helper.py"} | set(smoke_tests)
    record = group["narrow"]
    assert (
        record["left_transitive"] == ["backend/tests/test_outer.py"]
        and record["shards"] == checks.NARROW["merge_group"]["shards"]
    )
    assert record["tier"]["backend/tests/test_leaf.py"] == 2 and record["tier"]["backend/tests/test_helper.py"] == 5
    # A queue group keeps its Caddy job and contracts as the selection decided.
    assert (group["caddy"], group["contracts"]) == (full["caddy"], full["contracts"])
    # A hub (more than HUB_TEST_USERS tests run it directly) is not followed to the second level.
    monkeypatch.setattr(checks, "HUB_TEST_USERS", 0)
    hub = checks.narrow(full, ["backend/leaf.py"], "merge_group", root=tmp_path)
    assert "backend/tests/test_helper.py" not in hub["python"]
    # A light queue group's summary says where the rest runs.
    assert "release validation" in checks.narrow_summary({**record, "left_over_budget": [], "dropped": []})


def test_release_validation_selects_the_full_closure_so_it_runs_what_a_queue_group_leaves_out():
    """A queue group drops tests more than two levels away; release validation's incremental runs (every change since the
    last full validation, which runs once in 24 hours) select with pr_checks.selection, which narrowing never changes."""
    source = (ROOT / "scripts/release_increment.py").read_text()
    assert "pr_checks.selection(" in source and "narrow" not in source and "--light" not in source
    for name in ("ci.yml", "train.yml", "release.yml", "hotfix.yml"):
        assert "--light" not in (ROOT / ".github/workflows" / name).read_text(), name


def test_a_light_plan_adds_the_smoke_set_only_when_it_drops_a_test_and_packs_with_the_seconds_it_capped_by(
    tmp_path, monkeypatch
):
    """Codex review: the cap alone can drop tests, so the smoke set waits for it; and the VMs are packed with the same
    seconds the cap used (the committed table under the run's timings), so a VM is not planned from a guess."""
    smoke_tests = checks.smoke(ROOT)
    direct = [f"backend/tests/test_direct_{i:02}.py" for i in range(14)]
    collected = Counter(dict.fromkeys([*direct, *smoke_tests], 1))
    fake_collection(monkeypatch, lambda: collected)
    monkeypatch.setattr(checks, "merge_parent", lambda base: base)
    monkeypatch.setattr(checks, "image_checks", lambda changed: None)
    monkeypatch.setattr(checks, "changed_files", lambda base, head="HEAD", only=None: [] if only else ["backend/x.py"])
    monkeypatch.setattr(checks, "DependencyMap", lambda root, workers=1: "graph")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    size = {"n": 14}

    def fake_selection(changed, event, base=None, added=None, graph=None, head="HEAD"):
        empty = {"caddy": False, "contracts": False, "conformance": False, "rust": []}
        return {**empty, "python": direct[: size["n"]], "reason": "measured", "uncertain": []}

    def fake_narrow(picked, changed, event, added=None, graph=None):
        tier = dict.fromkeys(picked["python"], 2) | dict.fromkeys(smoke_tests, 1)
        record = {"event": event, "depth": 1, "shards": 4, "budget_seconds": checks.narrow_budget(4), "smoke": False}
        record |= {"left_transitive": [], "tier": tier, "smoke_unless_capped": sorted(smoke_tests)}
        return {**picked, "python": sorted({*picked["python"], *smoke_tests}), "narrow": record}

    monkeypatch.setattr(checks, "selection", fake_selection)
    monkeypatch.setattr(checks, "narrow", fake_narrow)
    # The smoke set is about two minutes in all (its files are small); the direct files are ten minutes each.
    monkeypatch.setattr(
        checks, "committed_timings", lambda: dict.fromkeys(direct, 600.0) | dict.fromkeys(smoke_tests, 20.0)
    )
    # Fourteen ten-minute files: the cap drops some, so the smoke set runs (it ranks before them).
    plan = checks.prepare("pull_request", "base", tmp_path / "plan.json", light=True)
    assert plan["narrow"]["left_over_budget"] and plan["narrow"]["smoke"]
    assert set(smoke_tests) <= set(plan["python"])
    # Packed from the same seconds: no VM carries more than its share of the budget plus one file.
    python = [job for job in plan["matrix"]["include"] if job["suite"].startswith("python-")]
    loads = plan["estimated_seconds"][: len(python)]
    assert (
        len(python) == 4
        and max(loads) <= sum(loads) / 4 + 600
        and sum(loads) <= checks.narrow_budget(4) + 600 * len(smoke_tests)
    )
    # Two files fit: nothing is dropped, so the smoke set does not run.
    size["n"] = 2
    plan = checks.prepare("pull_request", "base", tmp_path / "plan.json", light=True)
    assert plan["python"] == direct[:2] and not plan["narrow"]["smoke"] and not plan["narrow"]["left_over_budget"]


def test_a_queue_group_follows_shared_test_modules_and_reads_by_repository_listers(tmp_path):
    light_tree(tmp_path)
    source(tmp_path, "backend/tests/test_shared.py", "from backend.leaf import LEAF\ndef test_x(): pass\n")
    source(tmp_path, "backend/tests/test_reuses.py", "from backend.tests.test_shared import LEAF\ndef test_y(): pass\n")
    source(tmp_path, "backend/tests/test_lists.py", "import importlib\nimportlib.import_module(name)\n")
    full = checks.selection(["backend/leaf.py"], "merge_group", root=tmp_path)
    group = checks.narrow(full, ["backend/leaf.py"], "merge_group", root=tmp_path)
    # A test module that other tests import is followed like any module; a file that may load anything is level 1.
    assert {"backend/tests/test_reuses.py", "backend/tests/test_lists.py"} <= set(group["python"])
    light = checks.narrow(full, ["backend/leaf.py"], "pull_request", root=tmp_path)
    assert "backend/tests/test_lists.py" in light["python"] and "backend/tests/test_reuses.py" not in light["python"]
    # The queue group runs everything its pull request's light run did.
    assert set(light["python"]) <= set(group["python"])


def test_a_light_plan_packs_untimed_files_with_the_cap_estimate_and_keeps_the_smoke_set_past_the_budget(
    tmp_path, monkeypatch
):
    """Codex review, round 2: untimed files are packed with the seconds the cap estimated for them (not re-estimated
    from fewer files), and the smoke set runs even when changed tests alone fill the budget."""
    smoke_tests = checks.smoke(ROOT)
    changed = [f"backend/tests/test_changed_{i:02}.py" for i in range(12)]
    collected = Counter(dict.fromkeys([*changed, *smoke_tests], 10))
    fake_collection(monkeypatch, lambda: collected)
    monkeypatch.setattr(checks, "merge_parent", lambda base: base)
    monkeypatch.setattr(checks, "image_checks", lambda changed: None)
    monkeypatch.setattr(checks, "changed_files", lambda base, head="HEAD", only=None: [] if only else changed)
    monkeypatch.setattr(checks, "DependencyMap", lambda root, workers=1: "graph")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)

    def fake_selection(changed_files, event, base=None, added=None, graph=None, head="HEAD"):
        empty = {"caddy": False, "contracts": False, "conformance": False, "rust": []}
        return {**empty, "python": [*changed, "backend/tests/test_far.py"], "reason": "measured", "uncertain": []}

    def fake_narrow(picked, changed_files, event, added=None, graph=None):
        tier = dict.fromkeys(changed, 0) | dict.fromkeys(smoke_tests, 1)
        record = {"event": event, "depth": 1, "shards": 4, "budget_seconds": checks.narrow_budget(4), "smoke": True}
        record |= {"left_transitive": ["backend/tests/test_far.py"], "tier": tier, "smoke_unless_capped": []}
        return {**picked, "python": sorted({*changed, *smoke_tests}), "narrow": record}

    monkeypatch.setattr(checks, "selection", fake_selection)
    monkeypatch.setattr(checks, "narrow", fake_narrow)
    # Twelve ten-minute changed tests fill the budget alone; the smoke set still runs.
    monkeypatch.setattr(checks, "committed_timings", lambda: dict.fromkeys(changed, 600.0))
    plan = checks.prepare("pull_request", "base", tmp_path / "plan.json", light=True)
    assert set(smoke_tests) | set(changed) == set(plan["python"])
    # One timed file and the rest untimed: the VMs' planned load is the seconds the cap selected.
    monkeypatch.setattr(checks, "committed_timings", lambda: {changed[0]: 600.0})
    plan = checks.prepare("pull_request", "base", tmp_path / "plan.json", light=True)
    python = [job for job in plan["matrix"]["include"] if job["suite"].startswith("python-")]
    assert sum(plan["estimated_seconds"][: len(python)]) == pytest.approx(plan["narrow"]["selected_seconds"], abs=1)


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
@pytest.mark.parametrize("light", [False, True])
def test_no_planned_test_job_runs_past_the_target_for_a_full_or_narrowed_selection(tmp_path, monkeypatch, event, light):
    """Every Python VM of a plan finishes within the target (JOB_SECONDS, setup included, one file's margin), for the
    recorded full suite and for a narrowed plan (NARROW), in pull request and merge queue runs."""
    files = [f"backend/tests/test_{i:03}.py" for i in range(930)]
    fake_collection(monkeypatch, lambda: Counter(dict.fromkeys(files, 1)))
    monkeypatch.setattr(checks, "committed_timings", lambda: {})
    monkeypatch.setattr(checks, "image_checks", lambda changed, root=None: None)
    monkeypatch.setattr(checks, "merge_parent", lambda base: base)
    monkeypatch.setattr(checks, "script_changes", lambda base, head, changed, root=None: [])
    monkeypatch.setattr(checks, "changed_files", lambda base, head="HEAD", only=None: [] if only else ["backend/x.py"])
    monkeypatch.setattr(checks, "DependencyMap", lambda root, workers=1: "graph")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    timings = tmp_path / "durations.json"
    timings.write_text(json.dumps({name: 25800 / 930 for name in files}))

    def fake_selection(changed, event, base=None, added=None, graph=None, head="HEAD"):
        empty = {"caddy": False, "contracts": False, "conformance": False, "rust": []}
        return {**empty, "python": list(files), "reason": "measured", "uncertain": []}

    def fake_narrow(picked, changed, event, added=None, graph=None):
        mode = checks.NARROW[event]
        record = {
            "event": event,
            "depth": mode["depth"],
            "shards": mode["shards"],
            "budget_seconds": checks.narrow_budget(mode["shards"]),
            "smoke": False,
            "smoke_unless_capped": [],
            "left_transitive": [],
            "tier": {name: 2 for name in picked["python"]},
        }
        return {**picked, "narrow": record}

    monkeypatch.setattr(checks, "selection", fake_selection)
    monkeypatch.setattr(checks, "narrow", fake_narrow)
    plan = checks.prepare(event, "base", tmp_path / "plan.json", timings, light=light)
    python = [job for job in plan["matrix"]["include"] if job["suite"].startswith("python-")]
    assert python and len(python) == len(plan["matrix"]["include"]) <= checks.MAX_JOBS
    if light:
        # The narrowed plan caps its VMs at the event's shards, and never runs more than that many.
        assert len(python) <= checks.NARROW[event]["shards"]
    else:
        assert len(python) == checks.job_count(25800, "python")
    python_loads = plan["estimated_seconds"]
    margin = 30  # a file's worth of one-worker time on each worker: files are whole
    assert max(python_loads) / checks.WORKERS + checks.SETUP_SECONDS["python"] <= checks.JOB_SECONDS + margin
    assert plan["job_target_seconds"] == checks.JOB_SECONDS
    assert all(
        seconds <= checks.JOB_SECONDS + margin
        for seconds in [s / checks.WORKERS + checks.SETUP_SECONDS["python"] for s in python_loads]
    )


def test_a_contracts_lane_whose_measured_files_overrun_is_split_and_warned(tmp_path, monkeypatch, capsys):
    # The release contracts can carry measured seconds (their own slow tests). Files are whole, so each file gets its
    # own timed VM, named contracts-N and run with -m slow; a single file past one VM's work is warned, not hidden.
    picked = {"python": [], "caddy": False, "conformance": False, "rust": [], "contracts": True}
    monkeypatch.setattr(checks, "selection", lambda *a, **kw: dict(picked))
    monkeypatch.setattr(checks, "changed_files", lambda *a, **kw: [])
    fake_collection(monkeypatch, Counter)
    timings = tmp_path / "durations.json"
    budget = (checks.JOB_SECONDS - checks.SETUP_SECONDS["python"]) * checks.WORKERS
    fits = round(budget * 0.8, 1)  # one file fits a VM; two together need two VMs
    timings.write_text(json.dumps({name: fits for name in checks.CONTRACT_TESTS}))
    plan = checks.prepare("pull_request", "base", tmp_path / "plan.json", timings_path=timings)
    jobs = [job for job in plan["matrix"]["include"] if job["suite"].startswith("contracts")]
    assert [job["suite"] for job in jobs] == ["contracts-1", "contracts-2"]
    assert sorted(sum((job["files"] for job in jobs), [])) == sorted(checks.CONTRACT_TESTS)
    assert "::warning::" not in capsys.readouterr().out
    assert set(plan["estimated_seconds"]) <= {0.0}  # the contracts VMs do not change the python loads
    over = budget + 400.0  # 100 s past one VM's target
    expected = int(over / checks.WORKERS + checks.SETUP_SECONDS["python"])
    timings.write_text(json.dumps({name: over for name in checks.CONTRACT_TESTS}))
    checks.prepare("pull_request", "base", tmp_path / "plan.json", timings_path=timings)
    assert f"::warning::A contracts VM is planned for {expected}s" in capsys.readouterr().out


def test_every_checkout_gives_up_in_three_minutes_and_is_tried_once_more():
    # A stalled fetch at the queue head once held five green groups for its job's whole 25-minute timeout.
    for name, job in workflow_jobs()["jobs"].items():
        steps = job.get("steps", [])
        at = [i for i, step in enumerate(steps) if "actions/checkout@" in step.get("uses", "")]
        if not at:
            continue
        assert len(at) == 2 and at[1] == at[0] + 1, name
        first, retry = steps[at[0]], steps[at[1]]
        assert first["id"] == "checkout_first" and first["continue-on-error"] is True, name
        assert retry["if"] == "${{ steps.checkout_first.outcome == 'failure' }}", name
        assert first["timeout-minutes"] == retry["timeout-minutes"] == 3, name
        assert first["uses"] == retry["uses"] and first["with"] == retry["with"], name


def test_cli_does_not_accept_abbreviated_options(monkeypatch, capsys):
    # `run --ret` could silently turn the retry on in a release workflow.
    monkeypatch.setattr(sys, "argv", ["pr_checks.py", "run", "unit", "--ret"])
    with pytest.raises(SystemExit) as stop:
        checks.main()
    assert stop.value.code == 2
    assert "unrecognized arguments: --ret" in capsys.readouterr().err


# A git command that reads history (beyond the one commit a shallow checkout has), run in this checkout: "git" in a call
# whose cwd is the repository root, or a test's git() helper bound to it. A temporary repository's git is not counted.
GIT_CALL = re.compile(r'\[\s*"git",(?:[^\]]|\n)*?\][^\n]*(?:\n[^\n]*){0,2}')
AT_ROOT = re.compile(r"cwd=(ROOT|REPO|REPO_ROOT|ROOT_DIR)\b")
READS_HISTORY = re.compile(r'"(rev-list|merge-base|log|describe|blame|show|diff)"|HEAD~|HEAD\^|origin/main')
ROOT_HELPER = re.compile(r"def git\(\*args\)[^\n]*\n(?:[^\n]*\n){0,3}[^\n]*cwd=ROOT\b")


def test_every_test_that_reads_this_checkouts_history_gets_a_full_checkout(tmp_path, monkeypatch):
    """A test VM checks out only the commit it tests unless its plan entry says "history" (pr_checks.HISTORY_TESTS): a
    test that counts commits or diffs against origin/main would otherwise see one commit and quietly run less."""
    names = subprocess.check_output(["git", "ls-files", "*.py"], cwd=ROOT, text=True).split()
    tests = [n for n in names if Path(n).name.startswith("test_") or n.endswith("_test.py")]
    found = set()
    for name in tests:
        text = (ROOT / name).read_text(encoding="utf-8")
        if '"git"' not in text:
            continue
        calls = (m.group(0) for m in GIT_CALL.finditer(text))
        if ROOT_HELPER.search(text) or any(AT_ROOT.search(c) and READS_HISTORY.search(c) for c in calls):
            found.add(name)
    assert found == checks.HISTORY_TESTS, "list a test that reads history in pr_checks.HISTORY_TESTS, or drop it there"

    history = "backend/tests/test_history.py"
    monkeypatch.setattr(checks, "HISTORY_TESTS", frozenset({history}))
    picked = {"python": [history, "backend/tests/test_other.py"], "caddy": False}
    picked |= {"conformance": False, "rust": [], "contracts": False}
    monkeypatch.setattr(checks, "selection", lambda *a, **kw: dict(picked))
    monkeypatch.setattr(checks, "changed_files", lambda *a, **kw: [])
    fake_collection(monkeypatch, lambda: Counter({history: 1, "backend/tests/test_other.py": 1}))
    monkeypatch.setattr(checks, "CEILING", {"pull_request": 2, "merge_group": 2})
    monkeypatch.setattr(checks, "size_groups", lambda counts, *a, **kw: _two_groups(counts))
    jobs = checks.prepare("pull_request", "base", tmp_path / "plan.json")["matrix"]["include"]
    marked = {job["suite"]: job.get("history", False) for job in jobs}
    assert marked == {"python-1": True, "python-2": False}

    # The Rust tests VM always keeps full history: the Rust updater test reads main's parser from origin/main.
    picked |= {"conformance": True, "rust": ["runner-rs"]}
    jobs = checks.prepare("pull_request", "base", tmp_path / "plan.json")["matrix"]["include"]
    assert {job["suite"]: job.get("history", False) for job in jobs}["rust-tests"] is True


def _two_groups(counts):
    split = [[name] for name in sorted(counts)]
    return {"split": split, "loads": [1.0] * len(split), "target": 330}
