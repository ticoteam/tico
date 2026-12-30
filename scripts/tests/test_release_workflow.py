"""Optional release jobs carry unchanged apps forward without bypassing failed prerequisites."""

import json
import os
import re
from pathlib import Path
import subprocess

import pytest
import yaml

from scripts import release_increment as increment
from scripts import release_train as rt

ROOT = Path(__file__).resolve().parents[2]
JOBS = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]
CORE = {"validated", "release"}


def _runs(jobs, name, results, outputs, *, cancelled=False, inherited=(), ref="v0.6.1"):
    def parents(name):
        needs = jobs[name].get("needs", [])
        return [needs] if isinstance(needs, str) else needs

    def ancestors(name):
        return set(parents(name)).union(*(ancestors(parent) for parent in parents(name)))

    # GitHub's implicit success() includes transitive ancestors, including the caller of a reusable workflow.
    success = not cancelled and all(
        result == "success" for result in [*(results[parent] for parent in ancestors(name)), *inherited]
    )
    condition = jobs[name].get("if", "success()")
    if not re.search(r"\b(?:success|failure|cancelled|always)\(", condition) and not success:
        return False

    def value(match):
        parent, output = match.groups()
        assert parent in parents(name), f"{name} references a job outside its needs: {parent}"
        return repr(outputs.get(parent, {}).get(output, "") if output else results[parent])

    condition = condition.removeprefix("${{").removesuffix("}}").strip()
    condition = re.sub(r"needs\.([\w-]+)\.(?:outputs\.([\w-]+)|result)", value, condition)
    condition = condition.replace("github.ref_name", repr(ref))
    condition = re.sub(r"!(?!=)", " not ", condition).replace("&&", " and ").replace("||", " or ")
    return bool(
        eval(
            condition.strip(),
            {"__builtins__": {}},
            {
                "cancelled": lambda: cancelled,
                "success": lambda: success,
                "always": lambda: True,
                "contains": lambda haystack, needle: needle in haystack,
            },
        )
    )


def _schedule(*, published=False, dry_run=False, build=True, failures=(), ref="v0.6.1"):
    outputs = {
        "validated": {
            "published": "true" if published else "false",
            "dry_run": "" if "validated" in failures else str(dry_run).lower(),
            "build": str(build).lower(),
        },
        "electron-changes": {"build": str(build).lower()},
    }
    results = {}
    for name in JOBS:
        if _runs(JOBS, name, results, outputs, ref=ref):
            results[name] = "failure" if name in failures else "success"
        else:
            results[name] = "skipped"
    return results


@pytest.mark.parametrize("published", [False, True], ids=["normal-release", "published-rebuild"])
def test_release_build_and_carry_forward_schedules(published):
    # The desktop app is the Electron one (desktop/, desktop.yml) alone: no other desktop or company app job remains.
    assert set(JOBS) == CORE | {"macos", "macos-assets", "electron-changes", "electron", "electron-assets"}
    assert JOBS["electron"]["uses"] == "./.github/workflows/desktop.yml"
    results = _schedule(published=published)
    assert {name for name, result in results.items() if result == "success"} == JOBS.keys() - (
        {"release"} if published else set()
    )

    results = _schedule(published=published, build=False)
    assert {name for name, result in results.items() if result == "success"} == {
        "validated",
        "electron-changes",
        "electron-assets",
        *([] if published else ["release"]),
    }


def test_only_the_publishing_job_holds_write_tokens_and_it_never_runs_for_a_published_release():
    """The checks and the Mac decision (which runs the tag's scripts) run read-only; the one job with write tokens needs
    them and is skipped for a manual rebuild of an already published release."""
    assert JOBS["validated"]["permissions"] == {"actions": "read", "contents": "read"}
    assert "needs" not in JOBS["validated"] and "if" not in JOBS["validated"]
    assert JOBS["release"]["needs"] == "validated"
    assert JOBS["release"]["if"] == "needs.validated.outputs.published != 'true'"
    assert {"contents": "write", "packages": "write"}.items() <= JOBS["release"]["permissions"].items()


@pytest.mark.parametrize("ref", ["v0.6.0-rc.1"])
def test_a_prerelease_builds_the_desktop_app_and_the_mac_binaries(ref):
    results = _schedule(ref=ref)
    assert {"electron", "electron-assets", "macos", "macos-assets"} <= {
        name for name, result in results.items() if result == "success"
    }


def test_dry_run_and_failed_validation_never_start_optional_jobs():
    dry = _schedule(dry_run=True)
    assert {name for name, result in dry.items() if result == "success"} == CORE
    failed = _schedule(failures={"validated"})
    assert failed["validated"] == "failure"
    assert all(result == "skipped" for name, result in failed.items() if name != "validated")


@pytest.mark.parametrize(
    ("failed", "blocked"),
    [
        ("validated", JOBS.keys() - {"validated"}),
        ("release", JOBS.keys() - CORE),
        ("macos", {"macos-assets"}),
        ("electron-changes", {"electron", "electron-assets"}),
        ("electron", {"electron-assets"}),
    ],
)
def test_failed_prerequisites_block_dependents_even_with_outputs(failed, blocked):
    # A failed job can leave outputs behind.
    results = _schedule(published=failed not in CORE, failures={failed})
    assert results[failed] == "failure"
    assert all(results[name] == "skipped" for name in blocked)


def test_cancelled_workflow_never_starts_optional_jobs():
    results = dict.fromkeys(JOBS, "success")
    outputs = {name: {"build": "true"} for name in JOBS}
    for name in JOBS.keys() - CORE:
        assert not _runs(JOBS, name, results, outputs, cancelled=True)


@pytest.fixture
def app_build_decision(tmp_path, monkeypatch):
    """Execute the workflow's actual diff step against a tiny release history; only GitHub is stubbed."""
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Acme")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "release@acme.example")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Acme")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "release@acme.example")

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True, timeout=10
        ).stdout.strip()

    git("init", "-q")
    git("commit", "-qm", "Previous release", "--allow-empty")
    git("tag", "v1.0.0")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text('#!/bin/sh\nprintf "%s\\n" "$RELEASE_ASSETS"\n')
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')

    def decide(kind, paths=(), *, force=False, assets=None):
        # A previous release counts only with its updater manifests: the Electron app's three feeds.
        assets = assets or {"electron": "latest-mac.yml\nlatest.yml\nlatest-linux.yml"}[kind]
        git("checkout", "-qf", "--detach", "v1.0.0")
        for name in paths:
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("changed\n")
        git("add", ".")
        git("commit", "-qm", "Release candidate", "--allow-empty")
        sha = git("rev-parse", "HEAD")
        git("tag", "-f", "v1.0.1")
        output = tmp_path / "outputs"
        output.write_text("")
        env = {
            **os.environ,
            "GITHUB_REF_NAME": "v1.0.1",
            "GITHUB_SHA": sha,
            "GITHUB_OUTPUT": str(output),
            "FORCE": str(force).lower(),
            "RELEASE_ASSETS": assets,
        }
        script = next(step["run"] for step in JOBS[f"{kind}-changes"]["steps"] if step.get("id") == "diff")
        result = subprocess.run(
            ["bash", "-e", "-c", script], cwd=repo, env=env, capture_output=True, text=True, timeout=10
        )
        assert result.returncode == 0, result.stderr
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        assert values["previous"] == "v1.0.0"
        return values["build"] == "true"

    return decide


@pytest.mark.slow
@pytest.mark.parametrize(
    ("kind", "paths"),
    [
        ("electron", ["desktop/src/main/updateErrors.test.ts", "desktop/README.md", "desktop/docs/notes.md"]),
    ],
)
def test_support_only_changes_keep_the_previous_app_version(app_build_decision, kind, paths):
    assert not app_build_decision(kind, paths)


@pytest.mark.slow
@pytest.mark.parametrize(
    ("kind", "paths"),
    [
        (
            "electron",
            [
                "desktop/src/main/updater.ts",
                "desktop/package.json",
                "desktop/package-lock.json",
                "desktop/electron-builder.yml",
                "desktop/build/entitlements.mac.plist",
                ".github/workflows/desktop.yml",
            ],
        ),
    ],
)
def test_shipping_changes_still_build_even_alongside_docs(app_build_decision, kind, paths):
    for path in paths:
        assert app_build_decision(kind, ["desktop/README.md", path]), path


@pytest.mark.slow
@pytest.mark.parametrize("kind", ["electron"])
def test_unchanged_apps_build_when_forced_or_missing_previous_assets(app_build_decision, kind):
    assert not app_build_decision(kind)
    assert app_build_decision(kind, force=True)
    assert app_build_decision(kind, assets="other.json")


@pytest.mark.slow
def test_electron_builds_when_the_previous_release_lacks_a_feed(app_build_decision):
    # electron-assets carries the previous files forward only when all three feeds are there to carry.
    assert app_build_decision("electron", assets="latest-mac.yml\nlatest.yml")


@pytest.mark.slow
def test_the_desktop_app_builds_only_for_its_own_sources(app_build_decision):
    # Only desktop/ and its build workflow enter the app: a change anywhere else never rebuilds it.
    assert not app_build_decision("electron", ["app/src/main.rs", "backend/app.py", ".github/workflows/ci.yml"])


def _electron_asset_steps():
    return {step.get("name") or step.get("uses", "").split("@")[0]: step for step in JOBS["electron-assets"]["steps"]}


def test_a_new_electron_build_keeps_the_earlier_blockmaps_and_uploads_its_feeds_last():
    # Delta updates fetch the installed version's blockmap from the latest release, so a new build brings the earlier
    # ones along; the carry-forward path copies them with everything else. The feeds still go up last.
    steps = _electron_asset_steps()
    names = list(steps)
    keep = steps["Keep the earlier versions' blockmaps"]
    assert (
        names.index("actions/download-artifact")
        < names.index(keep["name"])
        < names.index("Add the Electron files to the release")
    )
    assert "outputs.build == 'true'" in keep["if"] and "outputs.previous != ''" in keep["if"]
    assert "--skip-existing" in keep["run"] and "--clobber" not in keep["run"]
    assert "--pattern '*.blockmap'" in steps["Carry the previous release's Electron files forward"]["run"]
    upload = steps["Add the Electron files to the release"]["run"].strip().splitlines()
    assert "! -name 'latest*.yml'" in "\n".join(upload[:-1]) and '"${feeds[@]}"' in upload[-1]
    report = steps["Report desktop asset upload failure"]
    assert report["if"] == "failure()" and report["continue-on-error"] is True
    assert "release-train" in report["run"]
    assert JOBS["electron-assets"]["permissions"] == {"contents": "write", "issues": "write"}


@pytest.mark.slow
@pytest.mark.parametrize(
    ("gh", "warned"),
    [
        ('printf "%s\\n" "$*" >> "$GH_LOG"', False),
        ('printf "%s\\n" "$*" >> "$GH_LOG"; echo "no assets match the file pattern" >&2; exit 1', True),
    ],
)
def test_keeping_the_earlier_blockmaps_is_best_effort(tmp_path, gh, warned):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(f"#!/bin/sh\n{gh}\n")
    (bin_dir / "gh").chmod(0o755)
    log = tmp_path / "gh.log"
    env = {
        **os.environ,
        "PATH": f'{bin_dir}{os.pathsep}{os.environ["PATH"]}',
        "GH_LOG": str(log),
        "PREVIOUS": "v1.0.0",
        "GITHUB_REPOSITORY": "acme/tico",
    }
    script = _electron_asset_steps()["Keep the earlier versions' blockmaps"]["run"]
    result = subprocess.run(["bash", "-e", "-c", script], cwd=ROOT, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    calls = log.read_text().splitlines()
    assert len(calls) == 1  # a release without blockmaps is not retried
    assert calls[0].startswith("release download v1.0.0 -R acme/tico --dir dist/electron --skip-existing")
    assert "--pattern *.zip.blockmap --pattern *.exe.blockmap" in calls[0]
    assert ("::warning::No earlier blockmaps from v1.0.0" in result.stdout) is warned


def test_publication_requires_clean_validation_when_the_candidate_changes_the_security_marker(tmp_path):
    base = "v0.6.1"
    version = "v0.6.2"
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)

    def commit():
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@acme.example",
                "commit",
                "-qm",
                "test",
                "--allow-empty",
            ],
            check=True,
            cwd=tmp_path,
        )
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()

    commit()
    subprocess.run(["git", "tag", base], check=True, cwd=tmp_path)
    marker = tmp_path / ".browser-security-release"
    marker.write_text("test fix task\n")
    subprocess.run(["git", "add", marker.name], check=True, cwd=tmp_path)
    sha = commit()
    output = tmp_path / "output"
    runs = tmp_path / "runs.json"
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\ncat "$RUNS"\n')
    gh.chmod(0o755)
    prefix = f"Validate {sha} as {version} from "
    normal = {"databaseId": 1, "displayTitle": prefix + base}
    wrong_base = {"databaseId": 2, "displayTitle": prefix + "v0.6.0 (no previous page files)"}
    clean = {"databaseId": 3, "displayTitle": prefix + base + " (no previous page files)"}
    select = next(step["run"] for step in JOBS["validated"]["steps"] if step.get("id") == "select")
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_SHA": sha,
        "GITHUB_REF_NAME": version,
        "GITHUB_REPOSITORY": "acme/tico",
        "GITHUB_OUTPUT": str(output),
        "RUNS": str(runs),
    }
    runs.write_text(json.dumps([normal, wrong_base]))
    refused = subprocess.run(["bash", "-e", "-c", select], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert refused.returncode == 1
    assert "omit_previous_page_assets=true" in refused.stdout
    runs.write_text(json.dumps([normal, wrong_base, clean]))
    subprocess.run(["bash", "-e", "-c", select], cwd=tmp_path, env=env, check=True)
    assert output.read_text() == "run=3\n"


# ---- The release train (train.yml), hotfixes (hotfix.yml) and the validations they dispatch (ci.yml) ----


def _workflow(name):
    data = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
    return data, data[True]  # PyYAML reads the `on:` key as True


def test_validation_is_dispatch_only_and_keeps_the_title_release_yml_finds():
    from scripts import release_train

    ci, on = _workflow("ci.yml")
    assert set(on) == {"workflow_dispatch"}
    assert (
        ci["run-name"]
        == "Validate ${{ inputs.candidate_sha }} as ${{ inputs.version }} from ${{ inputs.previous_release }}"
        "${{ inputs.anchor != '' && format(' (incremental on {0})', inputs.anchor) || '' }}"
        "${{ inputs.omit_previous_page_assets && ' (no previous page files)' || '' }}"
    )
    assert release_train.title("s", "v", "p") == "Validate s as v from p"
    # queue: max: a third dispatch waits instead of cancelling a queued one (a hotfix's validation hotfix.yml waits on).
    assert ci["concurrency"] == {"group": "manual-release-validation", "cancel-in-progress": False, "queue": "max"}
    # One release run per tag at a time, never cancelled: two would both rewrite its checksum files and update feeds.
    release, _ = _workflow("release.yml")
    assert release["concurrency"] == {"group": "release-${{ github.ref }}", "cancel-in-progress": False, "queue": "max"}


def test_an_incremental_validation_is_a_plan_on_an_anchor_and_the_gate_runs_only_what_it_lists():
    ci, on = _workflow("ci.yml")
    inputs = on["workflow_dispatch"]["inputs"]
    # The inputs are optional: an empty anchor is the full validation, unchanged. The dispatch stays small: the anchor,
    # the carried failed tests and the anchor's release; the candidate job makes the plan from its own checkout.
    for name in ("anchor", "carried", "anchor_previous"):
        assert inputs[name]["default"] == "" and inputs[name].get("required") is not True
    assert "plan" not in inputs
    jobs = ci["jobs"]
    assert "matrix" in jobs["candidate"]["outputs"] and "plan" in jobs["candidate"]["outputs"]
    plan_step = next(step for step in jobs["candidate"]["steps"] if step.get("id") == "plan")
    assert plan_step["if"] == "inputs.anchor != ''" and "release_increment.py plan" in plan_step["run"]
    assert "--root candidate" in plan_step["run"] and "--carried" in plan_step["run"]
    # The gate's VMs come from the candidate's plan (release_increment.matrix): the full matrix when the plan is empty.
    assert jobs["gate"]["strategy"]["matrix"] == "${{ fromJSON(needs.candidate.outputs.matrix) }}"
    # An incremental validation stops at its first failed part; a full one runs every part, to name every failure.
    assert jobs["gate"]["strategy"]["fail-fast"] == "${{ inputs.anchor != '' }}"
    # The measured timings run only in a full validation.
    assert jobs["test-timings"]["if"] == "inputs.anchor == ''"
    # The daily advisory scan: full validations only, outside the verdict (release-check needs neither it nor the CLIs).
    assert jobs["advisories"]["if"] == "inputs.anchor == ''" and jobs["advisories"]["continue-on-error"] is True
    assert "scripts/osv_gate.py scan" in jobs["advisories"]["steps"][-1]["run"]
    assert "advisories" not in jobs["release-check"]["needs"]
    steps = {step.get("name"): step for step in jobs["gate"]["steps"] if step.get("name")}
    assert "--suite" in steps["Run the candidate's unchanged release gate, this part"]["run"]


def test_a_validation_runs_hosted_and_an_incremental_ones_test_parts_even_when_the_switch_is_off():
    """Every part runs on GitHub-hosted runners. TICO_CI_HOSTED=false moves them to our own, except an incremental
    validation's python and browser parts, which need no large disk or Docker images."""
    ci, _ = _workflow("ci.yml")
    jobs = ci["jobs"]
    for name in ("candidate", "native-linux", "images", "web-journeys"):
        runs_on = str(jobs[name]["runs-on"])
        first = "ceiling" if name == "candidate" else "candidate"
        full = f"needs.{first}.outputs.github_full != 'true' && "
        assert runs_on.startswith("${{ vars.TICO_CI_HOSTED != 'false' && ") and full in runs_on, name
        assert "inputs.anchor" not in runs_on and first in str(jobs[name]["needs"]), name
        assert "runs-on=" in runs_on, name
    gate = str(jobs["gate"]["runs-on"])
    assert gate.startswith("${{ needs.candidate.outputs.github_full != 'true' && (vars.TICO_CI_HOSTED != 'false' && ")
    assert jobs["candidate"]["outputs"]["github_full"] == "${{ needs.ceiling.outputs.github_full }}"
    assert "inputs.anchor != ''" in gate and "matrix.part != 'product'" in gate and "'desktop'" not in gate
    assert "runs-on=" in gate
    # A hosted runner clears its unused SDKs only when it is short of disk: always doing it cost 47-143 s.
    for name in ("native-linux", "images"):
        step = next(step for step in jobs[name]["steps"] if step.get("name", "").startswith("Free disk"))
        assert step["if"] == "runner.environment == 'github-hosted'" and '"$free" -ge 30 ]' in step["run"], name
    # The gate's hosted parts start with about 85 GB free: no clean-up step on the critical path (47-143 s each). The
    # capacity preflight removes the unused SDKs only when a runner has less than the 35 GiB the gate needs.
    assert not [step for step in jobs["gate"]["steps"] if "Free disk" in step.get("name", "")]
    preflight = next(step for step in jobs["gate"]["steps"] if "capacity preflight" in step.get("name", ""))
    assert "hosted_release_check.py prepare" in preflight["run"]


@pytest.mark.parametrize(
    "seconds, full", [("4", ""), ("120", ""), ("121", "github_full=true\n"), ("", ""), ("not a number", "")]
)
def test_a_validation_leaves_github_when_its_first_job_waited_over_two_minutes(tmp_path, seconds, full):
    """The first job always runs on GitHub, so its own wait says how busy GitHub is. An unknown wait changes nothing."""
    ci, _ = _workflow("ci.yml")
    step = next(step for step in ci["jobs"]["ceiling"]["steps"] if step.get("id") == "wait")
    (tmp_path / "gh").write_text(f"#!/bin/sh\necho '{seconds}'\n[ -n '{seconds}' ]\n")
    (tmp_path / "gh").chmod(0o755)
    out = tmp_path / "out"
    out.touch()
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(out)}
    env |= {"GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ID": "1", "GITHUB_RUN_ATTEMPT": "1"}
    subprocess.run(["bash", "-e", "-c", step["run"]], env=env, check=True, capture_output=True)
    assert out.read_text() == full


def test_the_waits_for_this_runs_jobs_page_by_30_within_an_elapsed_time_bound():
    """The waits for the Linux binaries and the images poll this run's jobs. One 502 or dropped connection failed whole
    validations (Nov 18), so a failed poll became one more poll; then every 100-job request of run 48444715106's second
    attempt answered 502 for nearly 30 minutes while 30-job pages answered (Dec 9). Each wait now runs
    scripts/ci/wait_for_jobs.py (its own tests: test_wait_for_jobs.py) from the reviewed workflow commit, with the
    same required builds and bounds."""
    ci, _ = _workflow("ci.yml")
    waits = {
        (name, step["name"]): step
        for name, job in ci["jobs"].items()
        for step in job.get("steps", [])
        if step.get("name", "").startswith("Wait for the release")
    }
    assert sorted(waits) == [
        ("gate", "Wait for the release Linux binaries"),
        ("gate", "Wait for the release images"),
        ("images", "Wait for the release Linux binaries"),
    ]
    for (job, name), step in waits.items():
        assert "per_page" not in step["run"] and "gh api" not in step["run"], name
        assert "-control/scripts/ci/wait_for_jobs.py" in step["run"], name
    assert "--contains \"$NAME\" --count 1" in waits["images", "Wait for the release Linux binaries"]["run"]
    assert "--minutes 12" in waits["images", "Wait for the release Linux binaries"]["run"]
    assert "--contains linux-x86_64" in waits["gate", "Wait for the release Linux binaries"]["run"]
    assert "--minutes 25" in waits["gate", "Wait for the release Linux binaries"]["run"]
    assert "--count 3" in waits["gate", "Wait for the release images"]["run"]
    assert "--minutes 20" in waits["gate", "Wait for the release images"]["run"]
    # The images job builds from the candidate's checkout: the control script comes from the workflow commit and is
    # removed before any image build uses the tree as its context.
    steps = ci["jobs"]["images"]["steps"]
    at = next(i for i, step in enumerate(steps) if step.get("name") == "Wait for the release Linux binaries")
    control = steps[at - 1]["with"]
    assert control["ref"] == "${{ github.workflow_sha }}" and control["path"] == "job-wait-control"
    assert control["sparse-checkout"] == "scripts/ci/wait_for_jobs.py"
    assert "rm -rf job-wait-control" in steps[at]["run"]
    assert steps[at]["run"].rstrip().endswith('exit "$status"')


def test_the_full_validation_ceiling_is_hosted_and_every_runson_job_waits_for_it():
    """A ceiling of 20 full validations a UTC day, manual dispatches included: a hosted job counts today's full runs
    before any RunsOn VM starts, and every job that would start a VM waits for it."""
    ci, on = _workflow("ci.yml")
    jobs = ci["jobs"]
    assert jobs["ceiling"]["runs-on"] == "ubuntu-24.04"
    assert jobs["ceiling"]["permissions"] == {"actions": "read"}
    step = next(step for step in jobs["ceiling"]["steps"] if "ceiling reached" in step.get("run", ""))
    assert step["if"] == "inputs.anchor == ''" and step["env"]["CAP"] == "20"
    assert "$CAP full runs today; ceiling reached" in step["run"] and "created=$today" in step["run"]

    def waits_for_ceiling(name):
        needs = jobs[name].get("needs", [])
        needs = [needs] if isinstance(needs, str) else needs
        return "ceiling" in needs or any(waits_for_ceiling(dep) for dep in needs)

    vms = [name for name, job in jobs.items() if "runs-on=" in str(job["runs-on"])]
    assert "candidate" in vms and all(waits_for_ceiling(name) for name in vms)


def test_the_train_checks_out_the_whole_tree_it_diffs_and_never_keeps_its_token():
    """The train diffs main's history and reads the tags; it fetches only those (not every branch's history), with the
    token passed to that one command, never stored in the checkout."""
    train, _ = _workflow("train.yml")
    steps = train["jobs"]["train"]["steps"]
    checkout = next(step for step in steps if step.get("id") == "checkout")
    assert checkout["with"] == {"persist-credentials": False}
    assert "sparse-checkout" not in checkout["with"]
    fetch = steps[steps.index(checkout) + 1]["run"]
    assert (
        "--unshallow" in fetch
        and "refs/heads/main:refs/remotes/origin/main" in fetch
        and "refs/tags/*:refs/tags/*" in fetch
    )
    assert "git -c" in fetch and "git config" not in fetch


def test_train_triggers_match_the_script_and_every_acting_job_shares_one_lane():
    from scripts import release_train

    train, on = _workflow("train.yml")
    # No release windows: the only schedule is the backstop; pushes and finished validations drive the train.
    assert [entry["cron"] for entry in on["schedule"]] == [release_train.BACKSTOP_CRON]
    assert not hasattr(release_train, "CRONS") and not hasattr(release_train, "window_start")
    guard_env = train["jobs"]["guard"]["steps"][-1]["env"]
    assert guard_env["SCHEDULE"] == "${{ github.event.schedule }}"
    # Who approves a release is a repository variable both jobs read (docs/releasing.md#approval).
    assert guard_env["RELEASE_NEEDS_PERSON"] == "${{ vars.RELEASE_NEEDS_PERSON }}"
    assert train["jobs"]["train"]["env"]["RELEASE_NEEDS_PERSON"] == "${{ vars.RELEASE_NEEDS_PERSON }}"
    assert on["push"] == {"branches": ["main"]}
    assert on["workflow_run"] == {"workflows": ["Release validation"], "types": ["completed"], "branches": ["main"]}
    assert "workflow_dispatch" in on and "concurrency" not in train
    guard = train["jobs"]["guard"]
    # The guard is read-only and outside the lane: a push with nothing to do never queues behind or displaces a hotfix.
    assert "concurrency" not in guard and "environment" not in guard
    assert set(guard["permissions"].values()) == {"read"}
    hotfix, hotfix_on = _workflow("hotfix.yml")
    for job in (train["jobs"]["train"], hotfix["jobs"]["hotfix"]):
        assert job["concurrency"] == {"group": "release-train", "queue": "max"}
        assert job["environment"] == "release"
        assert "github.ref == 'refs/heads/main'" in job["if"]
        # Read access to pull requests and checks is for the release notes an approval issue carries.
        assert job["permissions"] == {
            "actions": "write",
            "contents": "write",
            "issues": "write",
            "packages": "write",
            "pull-requests": "read",
            "checks": "read",
        }
        for name in ("CANARY_URL", "STABLE_URL", "CANARY_UPDATE_KEY", "STABLE_UPDATE_KEY", "RELEASE_HOLD"):
            assert name in job["env"]
        assert "RELEASE_TAG_TOKEN" not in job["env"]
        # Logged in to ghcr.io before the script moves the images' latest tags.
        assert any("docker/login-action" in step.get("uses", "") for step in job["steps"])
    assert train["jobs"]["train"]["needs"] == "guard"
    inputs = hotfix_on["workflow_dispatch"]["inputs"]
    assert inputs["reason"]["required"] is True
    assert inputs["promote_stable"] == {**inputs["promote_stable"], "type": "boolean", "default": True}
    assert inputs["override_hold"] == {**inputs["override_hold"], "type": "boolean", "default": False}
    assert "--override-hold \"$OVERRIDE_HOLD\"" in hotfix["jobs"]["hotfix"]["steps"][-2]["run"]
    # Free text reaches the shell only through the environment, never pasted into a script.
    for name in ("train.yml", "hotfix.yml"):
        data, _ = _workflow(name)
        for job in data["jobs"].values():
            for step in job.get("steps", []):
                assert not re.search(r"inputs\.reason|workflow_run\.(display_title|html_url)", step.get("run", "")), (
                    name
                )


def test_the_train_starts_release_yml_on_the_tag_with_inputs_it_declares():
    from scripts import release_train
    import inspect

    _, on = _workflow("release.yml")
    declared = set(on["workflow_dispatch"]["inputs"])
    sent = re.findall(r'dispatch\("release\.yml", version, (\{[^}]*\})\)', inspect.getsource(release_train))
    assert sent and all(set(eval(literal)) <= declared for literal in sent)
    assert all(eval(literal)["latest"] == "false" for literal in sent)
    # latest defaults to false and only marks latest on explicit workflow_dispatch with latest=true;
    # the release train marks latest after stable promotes.
    release = JOBS["release"]
    assert release["env"]["LATEST"] == "${{ github.event_name == 'workflow_dispatch' && inputs.latest == true }}"
    assert on["workflow_dispatch"]["inputs"]["latest"]["default"] is False
    steps = {step.get("name"): step.get("run", "") for step in release["steps"]}
    assert (
        '[ "$LATEST" = false ] || tags+=(-t "ghcr.io/ticoteam/$image:latest")'
        in steps["Point the version tags at the validated images"]
    )
    assert '[ "$LATEST" = false ] && flags+=(--latest=false)' in steps["Publish the release"]
    # On a tag ref, a dispatched run takes its commit and version from the tag, as a push does.
    validated = JOBS["validated"]["steps"][0]["run"]
    assert 'echo "sha=$GITHUB_SHA"; echo "version=$GITHUB_REF_NAME"' in validated
    assert JOBS["electron-changes"]["steps"][-1]["env"]["FORCE"] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.desktop }}"
    )


def test_train_workflow_has_no_release_shots_and_runs_only_on_linux():
    train, on = _workflow("train.yml")
    assert set(train["jobs"]) == {"guard", "train"}
    assert on["push"]["branches"] == ["main"]
    assert not (ROOT / ".github" / "workflows" / "release-shots.yml").exists()
    assert all("macos" not in str(job.get("runs-on", "")) for job in train["jobs"].values())


def _loads(path):
    """The repo scripts a script needs at import: ROOT / "....py" paths it loads and sibling modules it imports."""
    text = path.read_text()
    needed = set(re.findall(r'ROOT / "([^"]+\.py)"', text))
    for name in re.findall(r"^(?:import|from) (\w+)", text, re.M):
        sibling = path.parent / f"{name}.py"
        if sibling.exists():
            needed.add(str(sibling.relative_to(ROOT)))
    return needed


def test_each_main_validation_hands_its_run_to_main_red_which_waits_for_it_to_finish():
    # The train dispatches validations with GITHUB_TOKEN, which starts no workflow_run: main-red.yml fired for none of
    # them from Nov 16 to Nov 18. ci.yml dispatches main-red itself, and a GITHUB_TOKEN dispatch does start a run.
    ci, _ = _workflow("ci.yml")
    job = ci["jobs"]["main-red"]
    assert job["needs"] == "release-check" and job["if"] == "always() && github.ref == 'refs/heads/main'"
    assert job["permissions"] == {"actions": "write", "contents": "read", "issues": "read"}
    by_name = {step.get("name"): step for step in job["steps"]}
    red_step, train_step = by_name["Hand this run to main-red.yml"], by_name["Hand this run to the release train"]
    for step in job["steps"]:
        assert step["continue-on-error"] is True  # a failed hand-off never turns the validation red
    assert (
        'gh workflow run main-red.yml --repo "$GITHUB_REPOSITORY" --ref main -f run_id="$GITHUB_RUN_ID"'
        == red_step["run"]
    )
    # The train's own workflow_run trigger is just as dead for these runs: ci.yml hands the run to the train too, and
    # the train's guard waits for it to finish before it reads it (scripts/release_train.py event_run).
    assert (
        'gh workflow run train.yml --repo "$GITHUB_REPOSITORY" --ref main -f validation_run="$GITHUB_RUN_ID"'
        == train_step["run"]
    )
    train, train_on = _workflow("train.yml")
    assert train_on["workflow_dispatch"]["inputs"]["validation_run"]["required"] is False
    guard_steps = train["jobs"]["guard"]["steps"]
    names = [step.get("name", "") for step in guard_steps]
    wait = guard_steps[names.index("Wait for the validation run to finish")]
    assert wait["if"] == "inputs.validation_run != ''" and "status --jq .status)\" = completed" in wait["run"]
    assert names.index("Wait for the validation run to finish") < len(guard_steps) - 1
    assert guard_steps[-1]["env"]["VALIDATION_RUN"] == "${{ inputs.validation_run }}"
    assert train["jobs"]["train"]["env"]["VALIDATION_RUN"] == "${{ inputs.validation_run }}"
    red, on = _workflow("main-red.yml")
    assert set(on) == {"workflow_dispatch"} and on["workflow_dispatch"]["inputs"]["run_id"]["required"] is True
    assert "workflow_run" not in str(red)
    alarm = red["jobs"]["alarm"]
    assert alarm["if"] == "github.ref == 'refs/heads/main'"
    names = [step.get("name", "") for step in alarm["steps"]]
    wait = names.index("Wait for the validation run to finish")
    assert wait < names.index("Tell the owners of the run")
    assert "status --jq .status)\" = completed" in alarm["steps"][wait]["run"]
    for name in ("alarm", "bisect"):
        runs = [step for step in red["jobs"][name]["steps"] if "main_red.py" in str(step.get("run", ""))]
        assert runs and all(step["env"]["RUN_ID"] == "${{ inputs.run_id }}" for step in runs), name


@pytest.mark.parametrize(
    "gate, images, web, scale, failed",
    [
        ("success", "success", "success", "success", None),
        ("failure", "success", "success", "success", "gate (failure)"),
        ("success", "skipped", "success", "success", "images (skipped)"),
        ("success", "success", "failure", "success", "web journeys (failure)"),
        ("success", "success", "success", "failure", "scale plans (failure)"),
    ],
)
def test_the_release_check_step_name_never_reads_as_a_result_and_its_exit_code_is_the_verdict(
    gate, images, web, scale, failed
):
    """A red gate once showed a step named "...passed" followed by exit 1: the name is neutral, the log names the part."""
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    (step,) = jobs["release-check"]["steps"]
    assert "pass" not in step["name"].lower() and "fail" not in step["name"].lower()
    assert (
        jobs["release-check"]["needs"] == ["gate", "images", "web-journeys", "scale-plans"]
        and jobs["release-check"]["if"] == "always()"
    )
    done = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        env={**os.environ, "GATE": gate, "IMAGES": images, "WEB": web, "SCALE": scale},
        capture_output=True,
        text=True,
    )
    assert done.returncode == (0 if failed is None else 1)
    if failed:
        assert f"::error::Release gate failed: {failed}" in done.stdout


def test_every_validation_opens_the_app_in_a_browser_and_a_red_journey_fails_the_release():
    """v0.6.278-282 shipped with every /next page broken: no part of the release check opened the app. The web
    journeys (web/e2e) run in every validation, full or incremental, on the candidate's build, and the verdict needs them."""
    ci, _ = _workflow("ci.yml")
    jobs = ci["jobs"]
    web = jobs["web-journeys"]
    assert web["needs"] == "candidate" and "if" not in web and "continue-on-error" not in web
    # Split in three by test; the verdict needs every shard (a matrix job's result fails when any shard does).
    assert web["strategy"]["matrix"]["shard"] == [1, 2, 3] and web["strategy"]["fail-fast"] is False
    assert "runs-on=" in str(web["runs-on"])
    checkout = next(step for step in web["steps"] if "actions/checkout" in step.get("uses", ""))
    assert checkout["with"]["ref"] == "${{ needs.candidate.outputs.sha }}"
    run = next(step for step in web["steps"] if step.get("name") == "The web app's journeys")
    assert run["working-directory"] == "web" and "npm run e2e" in run["run"]
    assert '--shard="$SHARD"' in run["run"] and run["env"]["SHARD"] == "${{ matrix.shard }}/3"
    assert "web-journeys" in jobs["release-check"]["needs"]


def test_every_validation_checks_the_hot_plans_at_scale_and_a_red_one_fails_the_release():
    """An empty test database plans the hot statements differently from an install with ANALYZE statistics: the scale
    plans run in every validation, full or incremental, on the candidate's own code, and the verdict needs them. A
    candidate from before the check passes with a notice."""
    jobs = _workflow("ci.yml")[0]["jobs"]
    scale = jobs["scale-plans"]
    assert scale["needs"] == "candidate" and "if" not in scale and "continue-on-error" not in scale
    assert scale["runs-on"] == "ubuntu-24.04" and scale["timeout-minutes"] <= 5
    checkout = next(step for step in scale["steps"] if "actions/checkout" in step.get("uses", ""))
    assert checkout["with"]["ref"] == "${{ needs.candidate.outputs.sha }}"
    run = scale["steps"][-1]
    assert run["if"] == "steps.has.outputs.check == 'true'" and "scripts/check_scale_plans.py" in run["run"]
    assert "--fast" not in run["run"]
    assert "scale-plans" in jobs["release-check"]["needs"]


def test_the_timings_refresh_reads_each_shards_latest_attempt_and_only_a_complete_set(tmp_path, monkeypatch):
    """A rerun of failed jobs uploads reports under the same file names as the attempt before it: extracted together,
    the earlier attempt's could overwrite the rerun's. Only each shard's latest attempt counts, and nothing is refreshed
    unless every python and browser shard of the gate reported."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("latest_reports", ROOT / "scripts/ci/latest_reports.py")
    latest_reports = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(latest_reports)

    def upload(attempt, shard, text):
        folder = tmp_path / "artifacts" / f"release-junit-7-{attempt}-{shard}"
        folder.mkdir(parents=True)
        (folder / f"{shard}-of-2.xml").write_text(text)

    upload(1, "python-1", "first")
    upload(2, "python-1", "rerun")
    upload(1, "python-2", "only")
    upload(1, "browser-1", "browser")
    matrix = json.dumps(
        {
            "include": [
                {"name": "product", "part": "product"},
                *({"name": n, "part": n.split("-")[0]} for n in ("python-1", "python-2", "browser-1")),
            ]
        }
    )
    output = tmp_path / "output"
    monkeypatch.setenv("MATRIX", matrix)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert latest_reports.main([str(tmp_path / "artifacts"), str(tmp_path / "results"), "release-junit-7-"]) == 0
    assert (tmp_path / "results" / "python-1-of-2.xml").read_text() == "rerun"
    assert (tmp_path / "results" / "python-2-of-2.xml").read_text() == "only"
    assert output.read_text() == "complete=true\n"

    # A shard without a report (or no reports at all) leaves the record as it is.
    assert latest_reports.collect(
        tmp_path / "artifacts", tmp_path / "r2", "release-junit-7-", matrix.replace("browser-1", "browser-2")
    ) == ["browser-2"]
    assert latest_reports.collect(tmp_path / "none", tmp_path / "r3", "release-junit-7-", matrix) == ["every shard"]
    assert latest_reports.collect(tmp_path / "artifacts", tmp_path / "r4", "release-junit-7-", "") == [
        "the gate's shard list"
    ]

    jobs = _workflow("ci.yml")[0]["jobs"]
    steps = jobs["test-timings"]["steps"]
    download = next(step for step in steps if "download-artifact" in step.get("uses", ""))
    assert "merge-multiple" not in download["with"]
    reports = next(step for step in steps if step.get("id") == "reports")
    assert "latest_reports.py" in reports["run"] and reports["env"]["MATRIX"] == "${{ needs.candidate.outputs.matrix }}"
    for step in steps[steps.index(reports) + 1 :]:
        assert step["if"] == "steps.reports.outputs.complete == 'true'", step


@pytest.mark.parametrize(
    ("rustup", "apt", "error"),
    [
        (0, 0, None),
        (1, 0, "Rust 1.99 did not install"),
        (0, 1, "musl-tools did not install"),
        (1, 1, "Rust 1.99 did not install"),
    ],
)
def test_the_linux_binaries_step_fails_when_either_side_by_side_install_fails(tmp_path, rustup, apt, error):
    """bash -e ignores a failure on the left of &&: a failed toolchain install once could leave the step green, and cargo
    would build on the VM's default toolchain. Both installs run side by side and each one's status is checked."""
    jobs = _workflow("ci.yml")[0]["jobs"]
    step = next(step for step in jobs["native-linux"]["steps"] if step.get("name") == "Install Rust and musl")
    for name, code in (("rustup", rustup), ("sudo", apt)):
        (tmp_path / name).write_text(f"#!/bin/sh\nexit {code}\n")
        (tmp_path / name).chmod(0o755)
    done = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "TARGET": "x86_64-unknown-linux-musl"},
        capture_output=True,
        text=True,
    )
    assert done.returncode == (0 if error is None else 1), done
    if error:
        assert f"::error::{error}" in done.stdout


def test_the_api_spec_is_generated_outside_the_verdict():
    """An optional step inside scale-plans shared its timeout with the required check; on its own job, outside
    release-check's needs, a failed or slow spec cannot fail a validation (release.yml generates it then)."""
    jobs = _workflow("ci.yml")[0]["jobs"]
    spec = jobs["api-spec"]
    assert spec["continue-on-error"] is True and spec["needs"] == "candidate"
    assert "api-spec" not in jobs["release-check"]["needs"]
    assert not any("openapi" in str(step) for step in jobs["scale-plans"]["steps"])
    upload = spec["steps"][-1]
    assert "upload-artifact" in upload["uses"] and upload["with"]["name"] == "api-spec"
    # A job timeout is a cancel (continue-on-error does not absorb it); a step timeout is a failure, which it does.
    slow = [step for step in spec["steps"] if "sqlite" in step.get("uses", "") or "openapi" in step.get("run", "")]
    assert len(slow) == 2 and all(step["timeout-minutes"] * 2 < spec["timeout-minutes"] for step in slow)
    # Optional: a failed spec is never one of a failed run's parts to rerun or blame.
    assert "api-spec" in increment.IGNORED_JOBS


# ---- ci.yml's ceiling: a hold until 00:00 UTC, never a red validation handed to the Release Owner ----

V0_6_471 = "Validate 97f2ffc4dde4231f0152cec6ae10b48da321fe4b as v0.6.471 from v0.6.470"
CEILING_SOURCE = '\x1b[36;1mif [ "$count" -ge "$CAP" ]; then echo "::error::$CAP full runs today; ceiling reached"; exit 1; fi\x1b[0m\n'


def _count_step():
    ci, _ = _workflow("ci.yml")
    return next(step for step in ci["jobs"]["ceiling"]["steps"] if "ceiling reached" in step.get("run", ""))


def _run_step(step, tmp_path, gh_script):
    """The step's script under the shell GitHub gives it: `bash -e {0}` when none is named, and with `shell: bash`
    `bash --noprofile --norc -eo pipefail {0}`. A fake gh on PATH answers the count."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "gh").write_text("#!/usr/bin/env bash\n" + gh_script)
    (bin_dir / "gh").chmod(0o755)
    shell = {None: ["bash", "-e"], "bash": ["bash", "--noprofile", "--norc", "-eo", "pipefail"]}[step.get("shell")]
    script = tmp_path / "step.sh"
    script.write_text(step["run"])
    env = {"PATH": "%s:%s" % (bin_dir, os.environ["PATH"]), "GITHUB_RUN_ID": "9", "REPO": "acme/tico"}
    env.update({key: str(value) for key, value in step["env"].items() if "${{" not in str(value)})
    return subprocess.run([*shell, str(script)], env=env, capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("below", [1, 0])
def test_the_ceiling_stops_the_last_full_run_of_the_day_on_its_own_message(tmp_path, below):
    step = _count_step()
    cap = int(step["env"]["CAP"])
    result = _run_step(step, tmp_path, "seq 1 %d\n" % (cap - below))
    if below:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ceiling reached" not in result.stdout
    else:
        # The run stays failed: a ceiling stop is never a green candidate the train or release.yml could ship.
        assert result.returncode != 0
        assert "::error::%d full runs today; ceiling reached" % cap in result.stdout


def test_a_failed_count_stops_the_run_as_an_error_and_never_as_an_allowed_run_or_a_ceiling_hold(tmp_path):
    """Under `bash -e` without pipefail, `count=$(gh api ... | wc -l)` was 0 when gh failed: a run the ceiling could
    not count went ahead. A lookup error now fails the job without the ceiling's message, so it is a genuine ceiling
    error: the Release Owner and the main-red alarm hear of it."""
    for gh in ("echo 'gh: Server Error (HTTP 502)' >&2; exit 1\n", "exit 0\n"):
        result = _run_step(_count_step(), tmp_path, gh)
        if gh == "exit 0\n":  # an empty answer is a count of 0: no runs today
            assert result.returncode == 0, result.stdout + result.stderr
            continue
        assert result.returncode != 0, result.stdout
        assert not rt.CEILING_ERROR.search(result.stdout)


def _hand_off(results, held_output):
    """The steps of ci.yml's main-red job that run, from release-check's result and the hold step's output."""
    ci, _ = _workflow("ci.yml")
    ran = []
    for step in ci["jobs"]["main-red"]["steps"]:
        condition = step.get("if", "success()")
        condition = condition.replace("needs.release-check.result", repr(results["release-check"]))
        condition = re.sub(
            r"steps\.([\w-]+)\.outputs\.([\w-]+)",
            lambda match: repr(held_output.get(match.group(1), {}).get(match.group(2), "")),
            condition,
        )
        condition = condition.replace("&&", " and ").replace("||", " or ")
        if eval(condition, {"__builtins__": {}}, {"success": lambda: True, "always": lambda: True}):
            ran.append(step.get("name") or step.get("uses"))
    return ran


def _github(monkeypatch, jobs, logs, title=V0_6_471):
    gh = rt.GitHub("ticoteam/tico", "token")
    run = {"id": 47935159264, "display_title": title, "status": "in_progress", "conclusion": None}
    monkeypatch.setattr(gh, "get", lambda path: run)
    monkeypatch.setattr(gh, "pages", lambda path, key=None, limit=10: jobs)
    monkeypatch.setattr(gh, "job_log", lambda job_id: logs.get(job_id, ""))
    return gh


@pytest.mark.parametrize(
    "case, results, ceiling_log, title, told",
    [
        # The v0.6.471 attempt (run 47935159264): the ceiling stopped it before any part ran.
        (
            "v0.6.471 ceiling stop",
            {"ceiling": "failure", "release-check": "failure"},
            "2026-12-07T22:32:42.2096662Z ##[error]12 full runs today; ceiling reached\n",
            V0_6_471,
            False,
        ),
        (
            "ceiling job error",
            {"ceiling": "failure", "release-check": "failure"},
            "2026-12-07T22:32:42.2075327Z gh: Server Error (HTTP 502)\n##[error]Process completed with exit code 1.\n",
            V0_6_471,
            True,
        ),
        ("validation failed", {"ceiling": "success", "release-check": "failure"}, "", V0_6_471, True),
        (
            "incremental failed",
            {"ceiling": "success", "release-check": "failure"},
            "##[error]12 full runs today; ceiling reached\n",
            V0_6_471 + " (incremental on %s)" % ("a" * 40),
            True,
        ),
        ("validation green", {"ceiling": "success", "release-check": "success"}, "", V0_6_471, False),
    ],
)
def test_only_a_confirmed_ceiling_stop_skips_the_release_owner_hand_off(
    monkeypatch, tmp_path, case, results, ceiling_log, title, told
):
    jobs = [{"id": 5, "name": "ceiling", "conclusion": results["ceiling"]}]
    gh = _github(monkeypatch, jobs, {5: CEILING_SOURCE + ceiling_log}, title)
    outputs = {}
    ci, _ = _workflow("ci.yml")
    hold = next(step for step in ci["jobs"]["main-red"]["steps"] if step.get("id") == "ceiling")
    if results["release-check"] == "failure":
        out = tmp_path / "out"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out))
        assert rt.cmd_ceiling_held(gh, 47935159264) == 0
        outputs = {"ceiling": dict(line.split("=", 1) for line in out.read_text().splitlines())}
    ran = _hand_off(results, outputs)
    assert ("Hand a red validation to the Release Owner" in ran) is told, case
    # The train still hears of every run: a stop holds it until 00:00 UTC, and does not consume its cut.
    assert "Hand this run to the release train" in ran
    # main-red.yml hears of every run but a confirmed hold, which would replace a red run's pending alarm (Review 1).
    assert ("Hand this run to main-red.yml" in ran) is (case != "v0.6.471 ceiling stop"), case
    assert (hold["name"] in ran) is (results["release-check"] == "failure")


def test_a_hold_check_that_cannot_read_the_run_tells_the_release_owner(monkeypatch, tmp_path):
    """Only positive evidence holds: the hold step fails (continue-on-error) and sets no output, so the hand-off runs."""
    gh = rt.GitHub("ticoteam/tico", "token")

    def fail(path):
        raise rt.Fail("GitHub GET actions/runs/9: 502 Server Error")

    monkeypatch.setattr(gh, "get", fail)
    with pytest.raises(rt.Fail):
        rt.cmd_ceiling_held(gh, 9)
    ci, _ = _workflow("ci.yml")
    hold = next(step for step in ci["jobs"]["main-red"]["steps"] if step.get("id") == "ceiling")
    assert hold["continue-on-error"] is True
    assert "Hand a red validation to the Release Owner" in _hand_off({"release-check": "failure"}, {})


def test_the_hold_step_reads_the_trains_own_files():
    """The hold step runs scripts/release_train.py, which loads its sibling modules at import: the hand-off job checks
    out every file train.yml's guard job does."""
    ci, _ = _workflow("ci.yml")
    train, _ = _workflow("train.yml")
    steps = ci["jobs"]["main-red"]["steps"]
    checkout = next(step for step in steps if "actions/checkout" in step.get("uses", ""))
    guard_checkout = next(
        step for step in train["jobs"]["guard"]["steps"] if "actions/checkout" in step.get("uses", "")
    )
    wanted = set(guard_checkout["with"]["sparse-checkout"].split())
    assert wanted | {"scripts/ci/tell_release_owner.sh"} <= set(checkout["with"]["sparse-checkout"].split())
    assert checkout["if"] == "needs.release-check.result == 'failure'"
    hold = next(step for step in steps if step.get("id") == "ceiling")
    assert hold["run"].startswith("python3 scripts/release_train.py ceiling-held")
    assert ci["jobs"]["main-red"]["permissions"]["actions"] in ("read", "write")  # the run's jobs and their logs


def test_a_hold_is_told_apart_before_main_red_hears_of_it_so_it_never_replaces_a_pending_red_alarm():
    """Review 1 (2026-12-18): main-red.yml's alarm runs one at a time and GitHub keeps only the newest pending run of a
    concurrency group. With one alarm running and a red run's alarm pending, a hold handed on next replaced the red
    alarm and then reported nothing. The hold check now comes first and a confirmed hold is not handed on."""
    red, _ = _workflow("main-red.yml")
    group = red["jobs"]["alarm"]["concurrency"]
    assert group["cancel-in-progress"] is False  # one at a time, newest pending wins: what makes the order matter
    ci, _ = _workflow("ci.yml")
    names = [step.get("name") for step in ci["jobs"]["main-red"]["steps"]]
    assert names.index("Tell a ceiling hold from a red validation") < names.index("Hand this run to main-red.yml")
    held = {"ceiling": {"held": "true"}}
    assert "Hand this run to main-red.yml" not in _hand_off({"release-check": "failure"}, held)
    assert "Hand this run to main-red.yml" in _hand_off({"release-check": "failure"}, {})  # the check failed: told
    assert "Hand this run to main-red.yml" in _hand_off({"release-check": "success"}, {})


def test_validation_pick_allows_missing_previous_tag_in_fresh_repo_and_fails_on_api_errors(tmp_path):
    """When validating the first release of a freshly cut-over repo against a prior GHCR tag whose git tag lives in the
    archived repo, a 404 on the previous tree treats base_marker as empty while non-404 API errors and candidate markers
    still fail."""
    ci, _ = _workflow("ci.yml")
    pick = next(step["run"] for step in ci["jobs"]["candidate"]["steps"] if step.get("id") == "pick")
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'case "$2" in\n'
        '  *git/trees/v0.6.599) echo "$PREV_OUT" >&2; exit "$PREV_EXIT" ;;\n'
        '  *git/trees/*) printf "%s" "$CAND_OUT"; exit 0 ;;\n'
        "esac\n"
        "exit 2\n"
    )
    gh.chmod(0o755)
    sha = "a" * 40
    base_env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_REPOSITORY": "acme/tico",
        "SHA": sha,
        "PREVIOUS": "v0.6.599",
        "VERSION": "v1.0.0",
        "ANCHOR": "",
        "CARRIED": "",
        "OMIT": "false",
    }

    def run_pick(out, prev_out, prev_exit, cand_out):
        return subprocess.run(
            ["bash", "-e", "-c", pick],
            cwd=tmp_path,
            env={
                **base_env,
                "GITHUB_OUTPUT": str(out),
                "PREV_OUT": prev_out,
                "PREV_EXIT": str(prev_exit),
                "CAND_OUT": cand_out,
            },
            capture_output=True,
            text=True,
        )

    # 404 on previous tag + no candidate marker -> succeeds (fresh repo first release)
    out = tmp_path / "out1"
    ok = run_pick(out, "gh: Not Found (HTTP 404)", 1, "")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert f"sha={sha}\nprevious=v0.6.599\nversion=v1.0.0\n" == out.read_text()

    # 404 on previous tag + candidate has browser-security marker -> still requires omit_previous_page_assets=true
    refused = run_pick(tmp_path / "out2", "gh: Not Found (HTTP 404)", 1, "deadbeef")
    assert refused.returncode == 1 and "omit_previous_page_assets=true" in refused.stdout

    # Non-404 API error on previous tag -> fails loudly instead of silently skipping
    errored = run_pick(tmp_path / "out3", "gh: Internal Server Error (HTTP 500)", 1, "")
    assert errored.returncode == 1 and "Could not read v0.6.599 tree" in errored.stdout
