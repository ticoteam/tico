"""Optional release jobs carry unchanged apps forward without bypassing failed prerequisites."""

import json
import os
import re
from pathlib import Path
import subprocess

import pytest
import yaml

from scripts import release_increment as increment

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
def test_support_only_changes_keep_the_previous_app_version(app_build_decision):
    assert not app_build_decision(
        "electron", ["desktop/src/main/updateErrors.test.ts", "desktop/README.md", "desktop/docs/notes.md"]
    )
    # Only desktop/ and its build workflow enter the app: a change anywhere else never rebuilds it.
    assert not app_build_decision("electron", ["app/src/main.rs", "backend/app.py", ".github/workflows/ci.yml"])


@pytest.mark.slow
def test_shipping_changes_still_build_even_alongside_docs(app_build_decision):
    for path in (
        "desktop/src/main/updater.ts",
        "desktop/package.json",
        "desktop/package-lock.json",
        "desktop/electron-builder.yml",
        "desktop/build/entitlements.mac.plist",
        ".github/workflows/desktop.yml",
    ):
        assert app_build_decision("electron", ["desktop/README.md", path]), path


@pytest.mark.slow
def test_unchanged_apps_build_when_forced_or_missing_previous_assets(app_build_decision):
    assert not app_build_decision("electron")
    assert app_build_decision("electron", force=True)
    assert app_build_decision("electron", assets="other.json")
    # electron-assets carries the previous files forward only when all three feeds are there to carry.
    assert app_build_decision("electron", assets="latest-mac.yml\nlatest.yml")


def _electron_asset_steps():
    return {step.get("name") or step.get("uses", "").split("@")[0]: step for step in JOBS["electron-assets"]["steps"]}


def test_a_new_electron_build_uploads_its_feeds_last_and_its_job_holds_only_its_own_tokens():
    # Delta updates fetch the installed version's blockmap from the latest release, so a new build brings the earlier
    # ones along before its own files go up, and the feeds an updater reads go up last.
    steps = _electron_asset_steps()
    names = list(steps)
    assert (
        names.index("actions/download-artifact")
        < names.index("Keep the earlier versions' blockmaps")
        < names.index("Add the Electron files to the release")
    )
    upload = steps["Add the Electron files to the release"]["run"].strip().splitlines()
    assert "! -name 'latest*.yml'" in "\n".join(upload[:-1]) and '"${feeds[@]}"' in upload[-1]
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
    assert ci["run-name"].startswith(
        "Validate ${{ inputs.candidate_sha }} as ${{ inputs.version }} from ${{ inputs.previous_release }}"
    )
    assert release_train.title("s", "v", "p") == "Validate s as v from p"


def test_the_full_validation_ceiling_is_hosted_and_every_runson_job_waits_for_it():
    """A ceiling of full validations a UTC day, manual dispatches included: a hosted job counts today's full runs
    before any RunsOn VM starts, every job that would start a VM waits for it, and the train predicts the same cap."""
    from scripts import release_train

    jobs = _workflow("ci.yml")[0]["jobs"]
    assert "runs-on=" not in str(jobs["ceiling"]["runs-on"])
    assert jobs["ceiling"]["permissions"] == {"actions": "read"}
    step = next(step for step in jobs["ceiling"]["steps"] if "ceiling reached" in step.get("run", ""))
    assert step["env"]["CAP"] == str(release_train.DAILY_FULL_CAP)

    def waits_for_ceiling(name):
        needs = jobs[name].get("needs", [])
        needs = [needs] if isinstance(needs, str) else needs
        return "ceiling" in needs or any(waits_for_ceiling(dep) for dep in needs)

    vms = [name for name, job in jobs.items() if "runs-on=" in str(job["runs-on"])]
    assert "candidate" in vms and all(waits_for_ceiling(name) for name in vms)


def test_the_train_never_keeps_its_token_in_the_checkout():
    """The train fetches main's history and the tags with the token passed to that one command, never stored."""
    train, _ = _workflow("train.yml")
    steps = train["jobs"]["train"]["steps"]
    checkout = next(step for step in steps if step.get("id") == "checkout")
    assert checkout["with"]["persist-credentials"] is False
    fetch = steps[steps.index(checkout) + 1]["run"]
    assert "git -c" in fetch and "git config" not in fetch


def test_train_triggers_match_the_script_and_every_acting_job_shares_one_lane():
    from scripts import release_train

    train, on = _workflow("train.yml")
    # No release windows: the only schedule is the backstop; pushes and finished validations drive the train.
    assert [entry["cron"] for entry in on["schedule"]] == [release_train.BACKSTOP_CRON]
    guard = train["jobs"]["guard"]
    # The guard is read-only and outside the lane: a push with nothing to do never queues behind or displaces a hotfix.
    assert "concurrency" not in guard and "environment" not in guard
    assert set(guard["permissions"].values()) == {"read"}
    hotfix, _ = _workflow("hotfix.yml")
    for job in (train["jobs"]["train"], hotfix["jobs"]["hotfix"]):
        # One lane that keeps pending hotfixes queued and never cancels a running release.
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
        assert "RELEASE_TAG_TOKEN" not in job["env"]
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
    # The train marks latest only after stable promotes; a dispatched release never does it on its own.
    assert all(eval(literal)["latest"] == "false" for literal in sent)
    assert on["workflow_dispatch"]["inputs"]["latest"]["default"] is False


def test_each_main_validation_hands_its_run_to_main_red_and_a_failed_hand_off_never_turns_it_red():
    # The train dispatches validations with GITHUB_TOKEN, which starts no workflow_run: main-red.yml fired for none of
    # them from Nov 16 to Nov 18. ci.yml dispatches main-red and the train itself.
    ci, _ = _workflow("ci.yml")
    job = ci["jobs"]["main-red"]
    assert job["needs"] == "release-check" and job["if"] == "always() && github.ref == 'refs/heads/main'"
    assert job["permissions"] == {"actions": "write", "contents": "read"}
    assert job["steps"] and all(step["continue-on-error"] is True for step in job["steps"])
    red, on = _workflow("main-red.yml")
    assert set(on) == {"workflow_dispatch"} and "workflow_run" not in str(red)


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


@pytest.mark.parametrize("part", ["web-journeys", "scale-plans"])
def test_every_validation_runs_each_required_part_on_the_candidate_and_never_skips_it(part):
    """v0.6.278-282 shipped with every /next page broken: no part of the release check opened the app. The web journeys
    and the scale plans run in every validation, full or incremental, on the candidate's own commit; the verdict needs
    each (test_the_release_check_step_name_never_reads_as_a_result_and_its_exit_code_is_the_verdict)."""
    job = _workflow("ci.yml")[0]["jobs"][part]
    assert job["needs"] == "candidate" and "if" not in job and "continue-on-error" not in job
    checkout = next(step for step in job["steps"] if "actions/checkout" in step.get("uses", ""))
    assert checkout["with"]["ref"] == "${{ needs.candidate.outputs.sha }}"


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
    """A failed or slow spec cannot fail a validation (release.yml generates it then), nor be a part to rerun or blame."""
    jobs = _workflow("ci.yml")[0]["jobs"]
    assert jobs["api-spec"]["continue-on-error"] is True
    assert "api-spec" not in jobs["release-check"]["needs"]
    assert "api-spec" in increment.IGNORED_JOBS
