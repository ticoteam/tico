"""First run: the runner sets the two bootstrap bots up from the catalog (`python -m runner_support catalog`,
runner_support/catalog_job.py).

No CLI and no network: the cloud is a fake client, and the catalog is a temporary directory.
"""

from pathlib import Path

from clients.tico import APIError

CONFIG = {"company_name": "Acme Ltd", "app_name": "Acme OS", "assistant_name": "Ada", "assistant_bot": "assistant"}
ONBOARDING = {
    "names": CONFIG,
    "answers": {
        "what_we_do": "we clean holiday homes",
        "customers": "owners",
        "team_size": "nine people",
        "work_arrives": ["email"],
        "repetitive_work": "chasing photos",
        "never_without_person": ["refunds"],
    },
    "selected": {
        "seo": {"template": "specialist", "display_name": "Sam", "instructions": "# Sam\n\n## Owns\n- the blog\n"}
    },
    "completed": True,
}
AGENT = """# {{bot_name}}

You are {{bot_name}} at {{company_name}}; {{app_name}} is where the work lives.

## Owns
- being useful
"""


def card(template, slug, bootstrap):
    return (
        f"template: {template}\nslug: {slug}\nname: The {slug.title()}\n"
        f"bootstrap: {'true' if bootstrap else 'false'}\nrequired: {'true' if bootstrap else 'false'}\n"
        f"summary: A bot.\nowns: []\nnever: []\nruntime: codex\n"
    )


def catalog(root):
    """A catalog with one bootstrap template and one the runner must leave to Agent Ops."""
    for template, slug, bootstrap in (
        ("assistant", "assistant", True),
        ("botops", "botops", True),
        ("specialist", "seo", False),
    ):
        directory = Path(root) / template
        directory.mkdir(parents=True)
        (directory / "card.yaml").write_text(card(template, slug, bootstrap))
        (directory / "AGENTS.md").write_text(AGENT)
        (directory / "employee.yaml").write_text('name: CHANGE-ME\ndisplay_name: "Change Me"\nschedules: []\n')
    return Path(root)


class FakeClient:
    """The cloud: this installation's names and its onboarding record, and nothing else."""

    def __init__(self, onboarding=ONBOARDING):
        self.record, self.seen = onboarding, []

    def get(self, path, **query):
        self.seen.append(path)
        if path == "config":
            return dict(CONFIG)
        if path == "setup":
            if self.record is None:
                raise APIError("not_found", "This server has no setup record", 404, False)
            return dict(self.record)
        raise APIError("not_found", path, 404, False)


def entry(bot, template=None, runner_id="r1", **config):
    row = {
        "bot": bot,
        "runner_id": runner_id,
        "state": "active",
        "config": {"runtime": "codex", "model": "gpt-6-sol", **config},
    }
    if template:
        row["config"]["template"] = template
    return row


def test_the_catalog_job_sets_a_bot_up_and_answers_on_stdout(tmp_path, monkeypatch):
    import io
    import json
    from runner_support import catalog_job

    monkeypatch.setenv("TICO_CATALOG_DIR", str(catalog(tmp_path / "catalog")))
    projects = tmp_path / "Companies/Acme"
    projects.mkdir(parents=True)
    path = projects / "bot-assistant"
    request = {
        "bots": [
            {"bot": "assistant", "entry": entry("assistant", "assistant"), "path": str(path), "action": "bootstrap"},
            {
                "bot": "botops",
                "entry": entry("botops", "botops"),
                "path": str(projects / "bot-agent-ops"),
                "action": "refresh",
            },
        ]
    }
    out = io.StringIO()
    catalog_job.main({"projects_dir": str(projects)}, FakeClient(), io.StringIO(json.dumps(request)), out)
    answer = json.loads(out.getvalue())
    assert answer == {
        "assistant": {"materialized": "materialized from catalog: assistant", "problem": ""},
        "botops": {"changed": [], "kept": [], "missing": ""},
    }
    assert "at Acme Ltd" in (path / "AGENTS.md").read_text()


def test_the_catalog_is_parsed_again_only_when_a_card_changes(tmp_path, monkeypatch):
    import os
    from clients import catalog

    card = tmp_path / "helper" / catalog.CARD
    card.parent.mkdir()
    card.write_text("title: Helper\n")
    parses = []
    real = catalog.yaml.safe_load
    monkeypatch.setattr(catalog.yaml, "safe_load", lambda text: parses.append(1) or real(text))
    assert catalog.cards(tmp_path)[0]["title"] == "Helper"
    catalog.cards(tmp_path)[0]["title"] = "changed by a caller"
    assert catalog.cards(tmp_path)[0]["title"] == "Helper" and len(parses) == 1
    card.write_text("title: Assistant helper\n")
    os.utime(card, ns=(card.stat().st_atime_ns, card.stat().st_mtime_ns + 10**9))
    assert catalog.cards(tmp_path)[0]["title"] == "Assistant helper" and len(parses) == 2


class ReportingClient(FakeClient):
    """The cloud, which also takes the computer's template refresh reports."""

    def __init__(self):
        super().__init__()
        self.posts = []

    def post(self, path, body=None, key=None):
        self.posts.append((path, body))
        return {"recorded": True}


def test_a_seat_bot_follows_its_template_and_the_refresh_is_reported(tmp_path, monkeypatch):
    from clients import catalog as C
    from runner_support import catalog_job

    root = catalog(tmp_path / "catalog")
    monkeypatch.setenv("TICO_CATALOG_DIR", str(root))
    projects = tmp_path / "Companies/Acme"
    path = C.materialize("specialist", "seo", projects, CONFIG, {}, display_name="Sam")
    (root / "specialist" / "AGENTS.md").write_text(AGENT + "\n## Done means\nThe page ranks.\n")
    client = ReportingClient()
    config = entry("seo", "specialist", template_version="0.6.0-rc.3")["config"]
    request = {"release": "0.6.0-rc.5", "bots": [{"bot": "seo", "entry": {"config": config}, "path": str(path)}]}
    answer = catalog_job.handle({"projects_dir": str(projects)}, client, request)
    assert answer == {"seo": {"changed": ["AGENTS.md"], "kept": [], "missing": ""}}
    assert (path / "AGENTS.md").read_text().startswith("# Sam\n") and "## Done means" in (
        path / "AGENTS.md"
    ).read_text()
    assert client.posts == [
        ("bots/seo/template/refresh", {"template": "specialist", "to_version": "0.6.0-rc.5", "updated": ["AGENTS.md"]})
    ]
    # Once the server has moved its version, a second start changes and reports nothing.
    config["template_version"] = "0.6.0-rc.5"
    assert catalog_job.handle({"projects_dir": str(projects)}, client, request)["seo"]["changed"] == []
    assert len(client.posts) == 1


def test_a_bot_whose_template_is_gone_is_left_alone_and_reported_once(tmp_path, monkeypatch):
    from runner_support import catalog_job

    monkeypatch.setenv("TICO_CATALOG_DIR", str(catalog(tmp_path / "catalog")))
    path = tmp_path / "bot-seo"
    path.mkdir()
    (path / "AGENTS.md").write_text("# Sam\n")
    client = ReportingClient()
    config = entry("seo", "seo-specialist")["config"]
    request = {"release": "0.6.0-rc.5", "bots": [{"bot": "seo", "entry": {"config": config}, "path": str(path)}]}
    answer = catalog_job.handle({}, client, request)
    assert answer == {"seo": {"changed": [], "kept": [], "missing": "seo-specialist"}}
    assert client.posts == [("bots/seo/template/refresh", {"template": "seo-specialist", "missing": True})]
    assert (path / "AGENTS.md").read_text() == "# Sam\n"
    config["template_missing"] = "seo-specialist"  # what the server recorded
    catalog_job.handle({}, client, request)
    assert len(client.posts) == 1


def test_a_starter_whose_template_was_retired_is_set_up_from_the_base_files(tmp_path, monkeypatch):
    # An upgrade retired the template of a starter first run made but no computer has set up yet: left waiting, the
    # runner would look for a repository nothing builds. It starts from the base files with its own name and job.
    from runner_support import catalog_job

    root = catalog(tmp_path / "catalog")
    (root / "_base" / "knowledge").mkdir(parents=True)
    (root / "_base" / "knowledge" / "README.md").write_text("Notes for {{bot_name}} at {{company_name}}.\n")
    monkeypatch.setenv("TICO_CATALOG_DIR", str(root))
    projects = tmp_path / "Companies/Acme"
    projects.mkdir(parents=True)
    path = projects / "bot-pr-writer"
    config = entry("pr-writer", "pr-writer", materialize=True, display_name="Pat", description="Writes press notes.")
    request = {"bots": [{"bot": "pr-writer", "entry": config, "path": str(path), "action": "bootstrap"}]}
    answer = catalog_job.handle({"projects_dir": str(projects)}, FakeClient(), request)
    assert answer == {"pr-writer": {"materialized": "materialized from catalog: _base", "problem": ""}}
    assert (path / "AGENTS.md").read_text() == "# Pat\n\nWrites press notes.\n"
    assert (path / "knowledge" / "README.md").read_text() == "Notes for Pat at Acme Ltd.\n"
    # A bot with a retired template that first run never asked to materialize is still Agent Ops' to build.
    other = entry("seo2", "gone-template")
    request = {"bots": [{"bot": "seo2", "entry": other, "path": str(projects / "bot-seo2"), "action": "bootstrap"}]}
    assert catalog_job.handle({"projects_dir": str(projects)}, FakeClient(), request)["seo2"]["materialized"] == ""
    assert not (projects / "bot-seo2").exists()


def test_a_planned_role_is_materialized_once_without_a_missing_template_warning(tmp_path, monkeypatch):
    from runner_support import catalog_job

    root = catalog(tmp_path / "catalog")
    (root / "_base").mkdir()
    monkeypatch.setenv("TICO_CATALOG_DIR", str(root))
    client = ReportingClient()
    path = tmp_path / "bot-ops"
    config = entry("ops", "_base", materialize=True, display_name="Operations", description="Plan shifts.")
    item = {"bot": "ops", "entry": config, "path": str(path), "action": "bootstrap"}
    request = {"bots": [item]}
    result = catalog_job.handle({"projects_dir": str(tmp_path)}, client, request)
    assert result["ops"]["materialized"] == "materialized from catalog: _base"
    assert (path / "AGENTS.md").read_text() == "# Operations\n\nPlan shifts.\n"
    (path / "AGENTS.md").write_text("My own instructions")
    item["action"] = "refresh"
    assert catalog_job.handle({}, client, request)["ops"]["missing"] == ""
    assert client.posts == []
    assert (path / "AGENTS.md").read_text() == "My own instructions"
