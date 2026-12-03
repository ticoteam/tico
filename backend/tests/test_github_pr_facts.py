"""Verified PR facts beside the metadata (backend/item_sources/github_facts.py): who applied a label and whether it came
after the head, which paths a PR changes on both sides of a rename, and the webhooks that make saved labels stale. A
wrong answer here lets an unapproved change skip a stage, so every unknown fails closed."""

import json

import pytest

from backend import github as G
from backend.item_sources import github as F
from backend.item_sources import github_facts as GF

REPO = "acme/app"
HEAD = "a" * 40
BOT = {"__typename": "Bot", "login": "tico-coder", "id": "BOT_1"}
REVIEWER = {"__typename": "User", "login": "Alice", "id": "U_ALICE"}
AUTHOR = {"__typename": "User", "login": "bob", "id": "U_BOB"}
ALLOWED = ["alice", "tico-coder[bot]"]


def graph(*events, labels=None, head=HEAD, committed="2026-11-10T10:00:00Z", more_events=False, more_labels=False):
    """GraphQL's pull request as LABELS_READ asks for it."""
    names = labels if labels is not None else [("L1", "ai:approved")]
    return {
        "headRefOid": head.upper(),
        "author": AUTHOR,
        "commits": {"nodes": [{"commit": {"oid": head, "committedDate": committed}}]},
        "labels": {"pageInfo": {"hasNextPage": more_labels}, "nodes": [{"id": i, "name": n} for i, n in names]},
        "pushes": {"nodes": []},
        "events": {"pageInfo": {"hasPreviousPage": more_events}, "nodes": list(events)},
    }


def labeled(at, actor, label=("L1", "ai:approved"), kind="LabeledEvent"):
    return {"__typename": kind, "createdAt": at, "label": {"id": label[0], "name": label[1]}, "actor": actor}


def meta(found, errors="", saved_head=HEAD, seen=None):
    return GF.labels_meta(
        GF.labels_read_of(found, errors), saved_head=saved_head, head_seen_at=seen, version=1, now="2026-11-10T12:00Z"
    )


def evaluate(found, errors="", blocked=(), seen=None):
    metadata = {"head_sha": HEAD, GF.LABELS: meta(found, errors, seen=seen)}
    return {label["name"]: label for label in GF.evaluate_trusted_labels(metadata, ALLOWED, blocked)}


# ----------------------------------------------------------------------------- who applied the label
def test_the_coding_bot_labeling_its_own_pr_is_not_a_trusted_review_and_an_allowlisted_reviewer_is():
    bot = evaluate(graph(labeled("2026-11-10T11:00:00Z", BOT)), blocked=["tico-coder[bot]"])["ai:approved"]
    assert bot["proven"] and bot["applied_by_id"] == "BOT_1"
    assert (bot["trusted_reviewer"], bot["trusted_for_head"]) == (False, False)
    person = evaluate(graph(labeled("2026-11-10T11:00:00Z", REVIEWER)), blocked=["tico-coder[bot]"])["ai:approved"]
    assert (person["trusted_reviewer"], person["fresh_for_head"], person["trusted_for_head"]) == (True, True, True)
    by_id = GF.evaluate_trusted_labels(
        {"head_sha": HEAD, GF.LABELS: meta(graph(labeled("2026-11-10T11:00Z", REVIEWER)))}, ["U_ALICE"]
    )
    assert by_id[0]["trusted_reviewer"] is True  # the immutable id alone is enough


def test_the_pr_author_and_a_person_named_like_an_allowed_bot_are_never_trusted():
    author = evaluate(graph(labeled("2026-11-10T11:00:00Z", AUTHOR)))
    metadata = {"head_sha": HEAD, GF.LABELS: meta(graph(labeled("2026-11-10T11:00:00Z", AUTHOR)))}
    assert GF.evaluate_trusted_labels(metadata, ["bob", "U_BOB"])[0]["trusted_reviewer"] is False  # self-approval
    assert author["ai:approved"]["trusted_reviewer"] is False
    impostor = {"__typename": "User", "login": "tico-coder", "id": "U_IMPOSTOR"}
    assert evaluate(graph(labeled("2026-11-10T11:00:00Z", impostor)))["ai:approved"]["trusted_reviewer"] is False


def test_a_label_renamed_since_it_was_applied_is_matched_by_its_id():
    found = graph(labeled("2026-11-10T11:00:00Z", REVIEWER, label=("L1", "lgtm")), labels=[("L1", "ai:approved")])
    label = evaluate(found)["ai:approved"]
    assert (label["proven"], label["applied_by_login"]) == (True, "Alice")


# ----------------------------------------------------------------------------- commit freshness
@pytest.mark.parametrize(
    ("applied", "fresh"),
    [("2026-11-10T09:59:59Z", False), ("2026-11-10T10:00:00Z", False), ("2026-11-10T10:00:01Z", True)],
)
def test_a_label_is_fresh_only_when_applied_after_the_head_commit(applied, fresh):
    label = evaluate(graph(labeled(applied, REVIEWER)))["ai:approved"]
    assert label["fresh_for_head"] is fresh
    assert label["trusted_for_head"] is fresh


def test_a_commit_made_before_the_label_but_pushed_after_it_is_not_fresh():
    """The commit date is when it was made; a push after the label (seen by Tico, or a force-push) moves the head's
    arrival past it."""
    seen_later = evaluate(graph(labeled("2026-11-10T11:00:00Z", REVIEWER)), seen="2026-11-10T11:30:00.000000Z")
    assert seen_later["ai:approved"]["fresh_for_head"] is False
    pushed = graph(labeled("2026-11-10T11:00:00Z", REVIEWER))
    pushed["pushes"] = {"nodes": [{"createdAt": "2026-11-10T11:05:00Z", "afterCommit": {"oid": HEAD}}]}
    assert evaluate(pushed)["ai:approved"]["fresh_for_head"] is False


def test_a_label_read_for_another_head_than_the_saved_one_proves_nothing():
    label = meta(graph(labeled("2026-11-10T11:00:00Z", REVIEWER)), saved_head="b" * 40)["labels"][0]
    assert (label["proven"], label["unproven_reason"]) == (False, "partial")


# ----------------------------------------------------------------------------- fail closed
def test_an_unknown_actor_a_partial_answer_and_exhausted_pagination_prove_nothing():
    ghost = evaluate(graph(labeled("2026-11-10T11:00:00Z", None)))["ai:approved"]
    assert (ghost["proven"], ghost["unproven_reason"], ghost["trusted_reviewer"]) == (False, "unknown_actor", False)
    partial = evaluate(graph(labeled("2026-11-10T11:00:00Z", REVIEWER)), errors="timeout")["ai:approved"]
    assert (partial["proven"], partial["trusted_reviewer"]) == (False, False)
    old = graph(labeled("2026-11-10T11:00:00Z", REVIEWER, label=("L9", "other")), more_events=True)
    exhausted = evaluate(old)["ai:approved"]
    assert (exhausted["proven"], exhausted["unproven_reason"]) == (False, "events_exhausted")
    some_labels = meta(graph(labeled("2026-11-10T11:00:00Z", REVIEWER), more_labels=True))
    assert some_labels["partial"] and not some_labels["proven"] and not some_labels["labels"][0]["proven"]
    missing = graph(labeled("2026-11-10T11:00:00Z", REVIEWER))
    del missing["events"]
    assert meta(missing)["labels"][0]["proven"] is False


def test_a_label_removed_after_its_newest_add_is_not_proven():
    found = graph(
        labeled("2026-11-10T11:00:00Z", REVIEWER), labeled("2026-11-10T11:10:00Z", REVIEWER, kind="UnlabeledEvent")
    )
    assert evaluate(found)["ai:approved"]["unproven_reason"] == "removed_after"


# ----------------------------------------------------------------------------- saved, kept and invalidated
def pr_saved(c, head=HEAD):
    assert F.save_pr(c, REPO, 1, {"state": "open", "draft": False, "head_sha": head}, F.version_now())


def hook(c, action, head=HEAD):
    payload = {
        "action": action,
        "number": 1,
        "repository": {"full_name": REPO},
        "pull_request": {"number": 1, "state": "open", "head": {"sha": head}},
    }
    return F.webhook(c, "pull_request", payload)


def labels_of(c):
    return F.pr(c, REPO, 1)[GF.LABELS]


@pytest.mark.parametrize("action", ["labeled", "unlabeled", "synchronize"])
def test_a_label_or_push_webhook_marks_saved_labels_dirty_and_the_pr_due(company, action):
    with company.transaction() as c:
        pr_saved(c)
        before = F.version_now()
        assert GF.save_labels(c, REPO, 1, {**meta(graph(labeled("2026-11-10T11:00:00Z", REVIEWER))), "version": before})
        assert GF.evaluate_trusted_labels(F.pr(c, REPO, 1), ALLOWED)[0]["trusted_for_head"] is True
        c.execute("UPDATE item_metadata SET due_at=NULL")
        hook(c, action)
        saved = F.pr(c, REPO, 1)
        assert saved[GF.LABELS]["dirty"] is True and saved["due_at"]
        assert GF.evaluate_trusted_labels(saved, ALLOWED)[0]["trusted_for_head"] is False
        # A read that began before the webhook does not clear the mark; one after it does.
        assert GF.save_labels(c, REPO, 1, {**meta(graph(labeled("2026-11-10T11:00Z", REVIEWER))), "version": before})
        assert labels_of(c)["dirty"] is True
        after = F.version_now()
        assert GF.save_labels(c, REPO, 1, {**meta(graph(labeled("2026-11-10T11:00Z", REVIEWER))), "version": after})
        assert labels_of(c)["dirty"] is False
        assert not GF.save_labels(c, REPO, 1, {**labels_of(c), "version": before - 1})  # an older read never wins


def test_other_webhooks_leave_saved_labels_and_save_pr_keeps_the_facts(company):
    with company.transaction() as c:
        pr_saved(c)
        assert GF.save_labels(c, REPO, 1, meta(graph(labeled("2026-11-10T11:00:00Z", REVIEWER))))
        paths = GF.paths_meta(
            GF.paths_read_of({"files": [], "merge_base_commit": {"sha": "B"}}, "main", HEAD), version=1, now="x"
        )
        assert GF.save_paths(c, REPO, 1, paths)
        hook(c, "edited")
        assert labels_of(c)["dirty"] is False
        fields_before = {k: v for k, v in F.pr(c, REPO, 1).items() if k not in (GF.LABELS, GF.PATHS)}
        F.save_pr(c, REPO, 1, {"draft": True}, F.version_now())  # a later metadata save keeps both facts
        saved = F.pr(c, REPO, 1)
        assert saved[GF.LABELS] == labels_of(c) and saved[GF.PATHS]["base_sha"] == "b"
        assert saved["draft"] == 1 and saved["head_sha"] == fields_before["head_sha"]
        # A pushed head leaves the saved labels for the old head: not current, so never trusted for the new one.
        pr_saved(c, head="c" * 40)
        assert GF.evaluate_trusted_labels(F.pr(c, REPO, 1), ALLOWED)[0]["current"] is False
        assert GF.changed_paths(c, REPO, 1, HEAD, "b") is not None
        assert GF.changed_paths(c, REPO, 1, "c" * 40) is None and GF.changed_paths(c, REPO, 1, HEAD, "z") is None


def test_no_facts_are_saved_for_a_pr_tico_has_no_metadata_of(company):
    with company.transaction() as c:
        assert not GF.save_labels(c, REPO, 9, meta(graph()))
        assert not GF.save_paths(c, REPO, 9, {"version": 1})
        assert not GF.invalidate(c, REPO, 9, "labeled", 1)
        assert GF.evaluate_trusted_labels(None, ALLOWED) == []


# ----------------------------------------------------------------------------- paths
def test_a_rename_out_of_a_protected_path_still_touches_it():
    found, truncated = GF.changed_files(
        [{"filename": "docs/old.md", "previous_filename": ".github/workflows/ci.yml", "status": "renamed"}]
    )
    assert not truncated and found[0]["previous_path"] == ".github/workflows/ci.yml"
    assert GF.protected_paths_touched(found) is True
    saved = GF.paths_meta({"files": found, "base_sha": "B", "head_sha": HEAD}, version=1, now="x")
    assert saved["paths"] == [".github/workflows/ci.yml", "docs/old.md"]
    assert GF.protected_veto(saved) is True
    assert GF.protected_paths_touched(["docs/old.md"]) is False


@pytest.mark.parametrize(
    ("path", "hit"),
    [
        (".github/workflows/deep/ci.yml", True),
        ("CODEOWNERS", True),
        (".github/CODEOWNERS", True),
        ("./.GitHub/Workflows/x.yml", True),
        ("db/migrate/20260101_add.rb", True),
        ("lib/tasks/a.rake", True),
        ("lib/tasks/x/y/b.rake", True),
        ("lib/tasks/a.rb", False),
        ("src/CODEOWNERS", False),
        ("db/migrated.rb", False),
    ],
)
def test_protected_paths_match_their_globs(path, hit):
    assert GF.protected_paths_touched([path]) is hit


def test_a_cut_short_file_list_vetoes_whatever_it_lists():
    many = [{"filename": f"src/{i}.py", "status": "modified"} for i in range(GF.DIFF_FILES_MAX)]
    assert GF.changed_files(many)[1] is True
    assert GF.changed_files(None) == ([], True)
    assert GF.changed_files([{"status": "modified"}])[1] is True
    cut = GF.paths_meta(GF.paths_read_of({"files": many[:2]}, "main", HEAD), version=1, now="x")  # no merge base
    assert cut["paths_truncated"] is True and GF.protected_veto(cut) is True
    clean = GF.paths_meta(
        GF.paths_read_of({"files": many[:2], "merge_base_commit": {"sha": "B"}}, "main", HEAD), version=1, now="x"
    )
    assert (clean["paths_truncated"], GF.protected_veto(clean), GF.protected_veto(None)) == (False, False, True)


# ----------------------------------------------------------------------------- AppGitHub and the bounded re-read
class Service:
    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    def mint(self, repos, permissions):
        return "ghs_read", None

    def _call(self, method, path, headers=None, json=None, params=None):
        import httpx

        self.calls.append((method, path, json))
        status, body = self.answers.pop(0)
        return httpx.Response(status, json=body)


def test_app_github_reads_labels_apart_from_the_queue_read_and_paths_from_the_compare():
    assert "abel" not in G.FACT_READ and "last:1" in G.FACT_READ  # the queue's read is untouched
    found = graph(labeled("2026-11-10T11:00:00Z", REVIEWER))
    service = Service([(200, {"data": {"repository": {"pullRequest": found}}})])
    read = G.AppGitHub(service).read_pr_labels(REPO, 1)
    assert service.calls[0][2]["query"] == G.LABELS_READ and read["head_sha"] == HEAD and not read["partial"]
    assert (
        G.AppGitHub(Service([(200, {"data": {"repository": {"pullRequest": None}}})])).read_pr_labels(REPO, 1) is None
    )
    with pytest.raises(G.GitHubRefused):
        G.AppGitHub(Service([(200, {"errors": [{"message": "rate limited"}]})])).read_pr_labels(REPO, 1)
    compare = {"merge_base_commit": {"sha": "BASE"}, "files": [{"filename": "a.py", "status": "added"}]}
    service = Service([(200, {"base": {"ref": "main"}}), (200, compare)])
    paths = G.AppGitHub(service).pr_paths(REPO, 1, HEAD)
    assert service.calls[1][1] == f"/repos/acme/app/compare/main...{HEAD}"
    assert (paths["base_sha"], paths["paths_truncated"], paths["files"][0]["path"]) == ("base", False, "a.py")
    assert G.AppGitHub(Service([(200, {})])).pr_paths(REPO, 1, HEAD)["paths_truncated"] is True


class FactsGitHub:
    def __init__(self):
        self.asked = []

    def read_pr_labels(self, repo, number):
        self.asked.append(("labels", number))
        if number == 3:
            raise RuntimeError("GitHub is unavailable")
        return GF.labels_read_of(graph(labeled("2026-11-10T11:00:00Z", REVIEWER)), "")

    def pr_paths(self, repo, number, sha):
        self.asked.append(("paths", number))
        return GF.paths_read_of({"files": [], "merge_base_commit": {"sha": "B"}}, "main", sha)


def test_facts_are_read_only_for_demanded_prs_a_bounded_batch_a_pass(company, monkeypatch):
    with company.transaction() as c:
        for number in (1, 2, 3):
            assert F.save_pr(c, REPO, number, {"state": "open", "draft": False, "head_sha": HEAD}, F.version_now())
    gh = FactsGitHub()
    monkeypatch.setattr(GF, "_DEMANDS", {})
    assert GF.refresh_facts(company, gh) == 0 and gh.asked == []  # no demand: nothing is read
    GF.register_demand("broken", lambda conn: 1 / 0)
    GF.register_demand("skips", lambda conn: [(REPO, 1), ("ACME/app", 1), (REPO, 2), (REPO, 3), (REPO, 404)])
    monkeypatch.setattr(GF, "FACTS_BATCH", 2)
    assert GF.refresh_facts(company, gh) == 4
    assert gh.asked == [("labels", 1), ("paths", 1), ("labels", 2), ("paths", 2)]
    with company.read() as c:
        assert [w["number"] for w in GF.facts_wanted(c, F._h().now())] == [3]
    GF.refresh_facts(company, gh)  # the failed labels read is asked again on the next pass; its paths still saved
    with company.read() as c:
        assert [(w["labels"], w["paths"]) for w in GF.facts_wanted(c, F._h().now())] == [(True, False)]
        assert json.loads(json.dumps(F.pr(c, REPO, 1)[GF.LABELS]))["labels"][0]["proven"] is True
    GF.unregister_demand("skips")
    assert GF.refresh_facts(object(), object()) == 0  # a GitHub without the calls (FakeGitHub) reads nothing
