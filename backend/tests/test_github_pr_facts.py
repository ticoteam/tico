"""Verified PR facts beside the metadata (backend/item_sources/github_facts.py): who applied a label and whether it came
after the head, which paths a PR changes on both sides of a rename, and the webhooks that make saved facts stale. A
wrong answer here lets an unapproved change skip a stage, so every unknown fails closed."""

import pytest

from backend import github as G
from backend import heartbeat as HB
from backend.item_sources import github as F
from backend.item_sources import github_facts as GF

REPO = "acme/app"
HEAD = "a" * 40
BASE = "b" * 40
NOW = "2026-11-10T12:00:00.000000Z"
BOT = {"__typename": "Bot", "login": "tico-coder", "id": "BOT_1"}
REVIEWER = {"__typename": "User", "login": "Alice", "id": "U_ALICE"}
AUTHOR = {"__typename": "User", "login": "bob", "id": "U_BOB"}
ALLOWED = ["U_ALICE", "BOT_1"]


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


def meta(found, errors="", saved_head=HEAD, seen=None, now=NOW):
    return GF.labels_meta(
        GF.labels_read_of(found, errors), saved_head=saved_head, head_seen_at=seen, version=1, now=now
    )


def evaluate(found, errors="", blocked=(), seen=None):
    metadata = {"head_sha": HEAD, GF.LABELS: meta(found, errors, seen=seen)}
    return {label["name"]: label for label in GF.evaluate_trusted_labels(metadata, ALLOWED, blocked, now=NOW)}


# ----------------------------------------------------------------------------- who applied the label
def test_the_coding_bot_labeling_its_own_pr_is_not_a_trusted_review_and_an_allowlisted_reviewer_is():
    bot = evaluate(graph(labeled("2026-11-10T11:00:00Z", BOT)), blocked=["BOT_1"])["ai:approved"]
    assert bot["proven"] and bot["applied_by_id"] == "BOT_1"
    assert (bot["trusted_reviewer"], bot["trusted_for_head"]) == (False, False)
    person = evaluate(graph(labeled("2026-11-10T11:00:00Z", REVIEWER)), blocked=["BOT_1"])["ai:approved"]
    assert (person["trusted_reviewer"], person["fresh_for_head"], person["trusted_for_head"]) == (True, True, True)


def test_trust_is_by_immutable_id_only_never_a_login_and_never_the_author():
    """S5: a renamed account (another id under an allowed login) inherits nothing; the author's own id is blocked."""
    metadata = {"head_sha": HEAD, GF.LABELS: meta(graph(labeled("2026-11-10T11:00:00Z", REVIEWER)))}
    assert GF.evaluate_trusted_labels(metadata, ["alice", "Alice"], now=NOW)[0]["trusted_reviewer"] is False
    renamed = {"__typename": "User", "login": "Alice", "id": "U_SOMEONE_ELSE"}
    assert evaluate(graph(labeled("2026-11-10T11:00:00Z", renamed)))["ai:approved"]["trusted_reviewer"] is False
    author = {"head_sha": HEAD, GF.LABELS: meta(graph(labeled("2026-11-10T11:00:00Z", AUTHOR)))}
    assert GF.evaluate_trusted_labels(author, ["U_BOB"], now=NOW)[0]["trusted_reviewer"] is False  # self-approval


def test_a_label_renamed_since_it_was_applied_is_matched_by_its_id():
    found = graph(labeled("2026-11-10T11:00:00Z", REVIEWER, label=("L1", "lgtm")), labels=[("L1", "ai:approved")])
    label = evaluate(found)["ai:approved"]
    assert (label["proven"], label["applied_by_login"]) == (True, "Alice")


# ----------------------------------------------------------------------------- commit freshness and age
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


def test_labels_read_too_long_ago_are_not_current():
    """S4: a reread that keeps failing cannot leave an old approval current for ever."""
    metadata = {"head_sha": HEAD, GF.LABELS: meta(graph(labeled("2026-11-10T11:00:00Z", REVIEWER)))}
    ok = GF.evaluate_trusted_labels(metadata, ALLOWED, now="2026-11-10T12:10:00Z")[0]
    late = GF.evaluate_trusted_labels(metadata, ALLOWED, now="2026-11-10T12:20:00Z")[0]
    assert (ok["current"], late["current"], late["trusted_for_head"]) == (True, False, False)
    assert GF.evaluate_trusted_labels(metadata, ALLOWED, now="2026-11-10T12:20:00Z", max_age_s=3600)[0]["current"]


def test_a_label_read_for_another_head_than_the_saved_one_proves_nothing():
    label = meta(graph(labeled("2026-11-10T11:00:00Z", REVIEWER)), saved_head="c" * 40)["labels"][0]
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


@pytest.mark.parametrize("gap", ["null_event", "untyped_event", "null_label", "no_author", "author_without_id"])
def test_a_null_timeline_node_or_an_unknown_author_proves_nothing(gap):
    """S3: a null node in the timeline may hide the `unlabeled` that undid an approval; with no author id the
    self-approval check cannot run."""
    found = graph(labeled("2026-11-10T11:00:00Z", REVIEWER))
    if gap == "null_event":
        found["events"]["nodes"].append(None)
    elif gap == "untyped_event":
        found["events"]["nodes"].append({"createdAt": "2026-11-10T11:10:00Z"})
    elif gap == "null_label":
        found["labels"]["nodes"].append(None)
    elif gap == "no_author":
        found["author"] = None
    else:
        found["author"] = {"__typename": "User", "login": "bob"}
    saved = meta(found)
    assert saved["partial"] is True
    assert not any(label["proven"] for label in saved["labels"])
    metadata = {"head_sha": HEAD, GF.LABELS: saved}
    assert not any(label["trusted_reviewer"] for label in GF.evaluate_trusted_labels(metadata, ALLOWED, now=NOW))


def test_a_label_removed_after_its_newest_add_is_not_proven():
    found = graph(
        labeled("2026-11-10T11:00:00Z", REVIEWER), labeled("2026-11-10T11:10:00Z", REVIEWER, kind="UnlabeledEvent")
    )
    assert evaluate(found)["ai:approved"]["unproven_reason"] == "removed_after"


# ----------------------------------------------------------------------------- saved, kept and invalidated
def pr_saved(c, head=HEAD, base=BASE):
    metadata = {"state": "open", "draft": False, "head_sha": head, "base_sha": base, "base_ref": "main"}
    assert F.save_pr(c, REPO, 1, metadata, F.version_now())


def hook(c, action, head=HEAD, base=BASE, changes=None):
    payload = {
        "action": action,
        "number": 1,
        "repository": {"full_name": REPO},
        "pull_request": {"number": 1, "state": "open", "head": {"sha": head}, "base": {"ref": "main", "sha": base}},
        **({"changes": changes} if changes else {}),
    }
    return F.webhook(c, "pull_request", payload)


def fact(c, name=GF.LABELS):
    return F.pr(c, REPO, 1).get(name)


def labels_at(version, at=NOW):
    return {**meta(graph(labeled("2026-11-10T11:00:00Z", REVIEWER)), now=at), "version": version}


def paths_at(version, head=HEAD, base=BASE):
    before = {"base": {"ref": "main", "sha": base}, "head": {"sha": head}}
    return GF.paths_meta(GF.pr_files_read_of(before, before, [], head), version=version, now=NOW)


@pytest.mark.parametrize("action", ["labeled", "unlabeled", "synchronize"])
def test_a_label_or_push_webhook_marks_saved_labels_dirty_without_a_full_reread(company, action):
    with company.transaction() as c:
        pr_saved(c)
        before = F.version_now()
        assert GF.save_labels(c, REPO, 1, labels_at(before))
        assert GF.evaluate_trusted_labels(F.pr(c, REPO, 1), ALLOWED, now=NOW)[0]["trusted_for_head"] is True
        c.execute("UPDATE item_metadata SET due_at=NULL")
        hook(c, action)
        saved = F.pr(c, REPO, 1)
        assert saved[GF.LABELS]["dirty"] is True
        assert saved["due_at"] is None  # S9: the facts' own dirty mark drives their reread, not a full PR read
        assert GF.evaluate_trusted_labels(saved, ALLOWED, now=NOW)[0]["trusted_for_head"] is False
        # A read that began before the webhook does not clear the mark; one after it does.
        assert GF.save_labels(c, REPO, 1, labels_at(before))
        assert fact(c)["dirty"] is True
        assert GF.save_labels(c, REPO, 1, labels_at(F.version_now()))
        assert fact(c)["dirty"] is False
        assert not GF.save_labels(c, REPO, 1, labels_at(before - 1))  # an older read never wins


def test_a_webhook_before_the_first_read_saves_still_leaves_that_read_dirty(company):
    """S1: an `unlabeled` that lands while the first labels read is in flight is not lost because nothing was saved."""
    with company.transaction() as c:
        pr_saved(c)
        began = F.version_now()
        assert hook(c, "unlabeled") == [] and fact(c)["dirty"] is True
        assert GF.save_labels(c, REPO, 1, labels_at(began))
        assert fact(c)["dirty"] is True
        assert GF.evaluate_trusted_labels(F.pr(c, REPO, 1), ALLOWED, now=NOW)[0]["trusted_for_head"] is False


def test_a_new_base_branch_with_the_same_head_makes_saved_paths_stale(company):
    """S2: retargeting a PR changes its diff but not its head; the paths are keyed by both and a base change dirties
    them, as a push does."""
    with company.transaction() as c:
        pr_saved(c)
        assert GF.save_paths(c, REPO, 1, paths_at(F.version_now()))
        assert GF.changed_paths(c, REPO, 1) is not None
        hook(c, "edited")  # a title edit changes nothing
        assert GF.changed_paths(c, REPO, 1) is not None
        hook(c, "edited", changes={"base": {"ref": {"from": "main"}}})
        assert fact(c, GF.PATHS)["dirty"] is True and GF.changed_paths(c, REPO, 1) is None
        assert GF.protected_veto(fact(c, GF.PATHS)) is True
        assert GF.save_paths(c, REPO, 1, paths_at(F.version_now()))
        pr_saved(c, base="d" * 40)  # the saved PR now names another base
        assert GF.changed_paths(c, REPO, 1) is None
        assert GF.changed_paths(c, REPO, 1, HEAD, BASE) is not None
        hook(c, "synchronize")
        assert GF.changed_paths(c, REPO, 1, HEAD, BASE) is None


def test_save_pr_keeps_the_facts_and_saves_the_base_github_names(company):
    with company.transaction() as c:
        pr_saved(c)
        assert GF.save_labels(c, REPO, 1, labels_at(1))
        assert GF.save_paths(c, REPO, 1, paths_at(1))
        F.save_pr(c, REPO, 1, {"draft": True}, F.version_now())  # a later metadata save keeps both facts and the base
        saved = F.pr(c, REPO, 1)
        assert saved[GF.LABELS]["version"] == 1 and saved[GF.PATHS]["base_sha"] == BASE
        assert (saved["draft"], saved["base_sha"], saved["head_sha"]) == (1, BASE, HEAD)
        # A pushed head leaves the saved labels for the old head: not current, so never trusted for the new one.
        pr_saved(c, head="c" * 40)
        assert GF.evaluate_trusted_labels(F.pr(c, REPO, 1), ALLOWED, now=NOW)[0]["current"] is False
        assert GF.changed_paths(c, REPO, 1) is None


def test_no_facts_are_saved_for_a_pr_tico_has_no_metadata_of(company):
    with company.transaction() as c:
        assert not GF.save_labels(c, REPO, 9, meta(graph()))
        assert not GF.save_paths(c, REPO, 9, {"version": 1})
        assert GF.invalidate(c, REPO, 9, "labeled", 1) == []
        assert GF.changed_paths(c, REPO, 9, HEAD, BASE) is None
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


def test_a_rename_without_its_old_path_and_a_name_with_a_newline_fail_closed():
    """S6: a rename GitHub gives no old path for may hide a protected source; `**` spans any character."""
    found, truncated = GF.changed_files([{"filename": "docs/old.md", "status": "renamed"}])
    assert truncated is True and found[0]["path"] == "docs/old.md"
    assert GF.protected_paths_touched([".github/workflows/evil\nname.yml"]) is True
    assert GF.protected_paths_touched(["db/migrate/a\n/b.rb"]) is True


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


def test_a_cut_short_or_moving_file_list_vetoes_whatever_it_lists():
    many = [{"filename": f"src/{i}.py", "status": "modified"} for i in range(GF.DIFF_FILES_MAX)]
    assert GF.changed_files(many)[1] is True
    assert GF.changed_files(None) == ([], True)
    assert GF.changed_files([{"status": "modified"}])[1] is True
    pr = {"base": {"ref": "main", "sha": BASE}, "head": {"sha": HEAD}}
    clean = GF.paths_meta(GF.pr_files_read_of(pr, pr, many[:2], HEAD), version=1, now="x")
    assert (clean["paths_truncated"], GF.protected_veto(clean), GF.protected_veto(None)) == (False, False, True)
    moved_base = {**pr, "base": {"ref": "main", "sha": "e" * 40}}
    moved_head = {**pr, "head": {"sha": "f" * 40}}
    for before, after in ((pr, moved_base), (pr, moved_head), (moved_head, moved_head)):
        cut = GF.paths_meta(GF.pr_files_read_of(before, after, many[:2], HEAD), version=1, now="x")
        assert cut["paths_truncated"] is True and GF.protected_veto(cut) is True
    assert GF.pr_files_read_of(pr, pr, None, HEAD)["paths_truncated"] is True


# ----------------------------------------------------------------------------- AppGitHub
class Service:
    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    def mint(self, repos, permissions):
        return "ghs_read", None

    def _call(self, method, path, headers=None, json=None, params=None):
        import httpx

        self.calls.append((method, path, json, params))
        status, body = self.answers.pop(0)
        return httpx.Response(status, json=body)


def test_app_github_reads_labels_apart_from_the_queue_read():
    assert "abel" not in G.FACT_READ and "timelineItems(last:1," in G.FACT_READ  # the queue's read stays one item
    found = graph(labeled("2026-11-10T11:00:00Z", REVIEWER))
    service = Service([(200, {"data": {"repository": {"pullRequest": found}}})])
    read = G.AppGitHub(service).read_pr_labels(REPO, 1)
    assert service.calls[0][2]["query"] == G.LABELS_READ and read["head_sha"] == HEAD and not read["partial"]
    assert (
        G.AppGitHub(Service([(200, {"data": {"repository": {"pullRequest": None}}})])).read_pr_labels(REPO, 1) is None
    )
    with pytest.raises(G.GitHubRefused):
        G.AppGitHub(Service([(200, {"errors": [{"message": "rate limited"}]})])).read_pr_labels(REPO, 1)


def test_app_github_reads_the_pr_s_own_files_between_two_reads_of_the_pr():
    pr = {"base": {"ref": "main", "sha": BASE.upper()}, "head": {"sha": HEAD}}
    page = [{"filename": f"f{i}.py", "status": "added"} for i in range(GF.FILES_PAGE)]
    service = Service([(200, pr), (200, page), (200, page[:3]), (200, pr)])
    paths = G.AppGitHub(service).pr_paths(REPO, 1, HEAD)
    assert [call[1] for call in service.calls] == ["/repos/acme/app/pulls/1"] + [
        "/repos/acme/app/pulls/1/files"
    ] * 2 + ["/repos/acme/app/pulls/1"]
    assert [call[3]["page"] for call in service.calls[1:3]] == [1, 2]
    assert (paths["base_sha"], paths["paths_truncated"], len(paths["files"])) == (BASE, False, GF.FILES_PAGE + 3)
    full = Service([(200, pr)] + [(200, page)] * 3 + [(200, pr)])
    assert G.AppGitHub(full).pr_paths(REPO, 1, HEAD)["paths_truncated"] is True  # at the cap: may have more
    moved = Service([(200, {**pr, "head": {"sha": "f" * 40}}), (200, pr)])
    assert G.AppGitHub(moved).pr_paths(REPO, 1, HEAD)["paths_truncated"] is True  # no files read for another head
    odd = Service([(200, pr), (200, {"message": "odd"}), (200, pr)])
    assert G.AppGitHub(odd).pr_paths(REPO, 1, HEAD)["paths_truncated"] is True


def test_app_github_read_pr_names_the_base():
    found = {"state": "OPEN", "merged": False, "isDraft": False, "headRefOid": HEAD, "baseRefName": "main"}
    found["baseRefOid"] = BASE.upper()
    service = Service([(200, {"data": {"repository": {"pullRequest": found}}})])
    read = G.AppGitHub(service).read_pr(REPO, 1)
    assert (read["base_ref"], read["base_sha"], read["head_sha"]) == ("main", BASE, HEAD)


def test_app_github_read_pr_names_the_checks_its_base_requires_and_keeps_going_without_them():
    """PR 6218: a head where the required `checks` never ran read as passed. The read of an open PR names what its
    base branch requires; when GitHub refuses that read, the PR is still read and says the rules are unread (None)."""
    found = {"state": "OPEN", "merged": False, "isDraft": False, "headRefOid": HEAD, "baseRefName": "main"}
    rules = [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "checks"}]}}]
    G._required_read.clear()
    service = Service([(200, {"data": {"repository": {"pullRequest": found}}}), (200, rules), (200, {})])
    read = G.AppGitHub(service).read_pr(REPO, 1)
    assert read["required_checks"] == ["checks"]
    assert [call[1] for call in service.calls[1:]] == [
        "/repos/acme/app/rules/branches/main",
        "/repos/acme/app/branches/main",
    ]
    G._required_read.clear()
    refused = Service([(200, {"data": {"repository": {"pullRequest": found}}}), (403, {"message": "no"})])
    read = G.AppGitHub(refused).read_pr(REPO, 1)
    assert read["head_sha"] == HEAD and read["required_checks"] is None


# ----------------------------------------------------------------------------- the bounded re-read
class FactsGitHub:
    def __init__(self, failing=()):
        self.asked, self.failing = [], set(failing)

    def read_pr_labels(self, repo, number):
        self.asked.append(("labels", number))
        if number in self.failing:
            raise RuntimeError("GitHub is unavailable")
        return GF.labels_read_of(graph(labeled("2026-11-10T11:00:00Z", REVIEWER)), "")

    def pr_paths(self, repo, number, sha):
        self.asked.append(("paths", number))
        pr = {"base": {"ref": "main", "sha": BASE}, "head": {"sha": sha}}
        return GF.pr_files_read_of(pr, pr, [], sha)


def open_prs(company, *numbers):
    with company.transaction() as c:
        for number in numbers:
            metadata = {"state": "open", "draft": False, "head_sha": HEAD, "base_sha": BASE}
            assert F.save_pr(c, REPO, number, metadata, F.version_now())


def wanted(company, at=None):
    with company.read() as c:
        return [(w["number"], w["labels"], w["paths"]) for w in GF.facts_wanted(c, at or F._h().now())]


def test_facts_are_read_only_for_demanded_prs_a_bounded_batch_a_pass(company, monkeypatch):
    open_prs(company, 1, 2, 3)
    gh = FactsGitHub(failing={3})
    monkeypatch.setattr(GF, "_DEMANDS", {})
    assert GF.refresh_facts(None, gh) == 0 and gh.asked == []  # S9: no demand, no connection opened, nothing read
    GF.register_demand("broken", lambda conn: 1 / 0)
    GF.register_demand("skips", lambda conn: [(REPO, 1), ("ACME/app", 1), (REPO, 2), (REPO, 3), (REPO, 404)])
    monkeypatch.setattr(GF, "FACTS_BATCH", 2)
    assert GF.refresh_facts(company, gh) == 4
    assert gh.asked == [("labels", 1), ("paths", 1), ("labels", 2), ("paths", 2)]
    assert wanted(company) == [(3, True, True)]
    GF.unregister_demand("skips")
    assert GF.refresh_facts(object(), object()) == 0  # a GitHub without the calls (FakeGitHub) reads nothing


def test_a_failing_pr_is_backed_off_and_untrusted_and_cannot_starve_the_others(company, monkeypatch):
    """S4, S7: a failed labels read marks the saved labels dirty and backs the PR off, so the next pass reads the
    healthy PRs the demand names after it; eligibility is checked lazily, never cut at a fixed count first."""
    open_prs(company, 1, 2, 3, 4)
    monkeypatch.setattr(GF, "_DEMANDS", {})
    GF.register_demand("skips", lambda conn: [(REPO, n) for n in (1, 2, 3, 4)])
    monkeypatch.setattr(GF, "FACTS_BATCH", 2)
    with company.transaction() as c:
        assert GF.save_labels(c, REPO, 1, labels_at(1, at=F._h().now()))
        GF.save_paths(c, REPO, 1, paths_at(1))
        c.execute("UPDATE item_metadata SET fields=json_set(fields, '$.labels_meta.read_at', '2000-01-01T00:00:00Z')")
    gh = FactsGitHub(failing={1, 2})
    GF.refresh_facts(company, gh)
    assert gh.asked == [("labels", 1), ("labels", 2), ("paths", 2)]
    with company.read() as c:
        assert F.pr(c, REPO, 1)[GF.LABELS]["dirty"] is True
        assert F.pr(c, REPO, 1)[GF.RETRY]["failures"] == 1
    gh.asked.clear()
    GF.refresh_facts(company, gh)
    assert gh.asked == [("labels", 3), ("paths", 3), ("labels", 4), ("paths", 4)]
    later = F._h().shift(F._h().now(), seconds=GF.RETRY_FIRST_S + 1)
    assert [n for n, _, _ in wanted(company, later)] == [1, 2]
    gh.failing.clear()
    GF.refresh_facts(company, gh, later)
    with company.read() as c:
        assert GF.RETRY not in F.pr(c, REPO, 1) and F.pr(c, REPO, 1)[GF.LABELS]["dirty"] is False


def test_a_pass_starts_no_read_past_its_budget(company, monkeypatch):
    open_prs(company, 1)
    monkeypatch.setattr(GF, "_DEMANDS", {})
    GF.register_demand("skips", lambda conn: [(REPO, 1)])
    gh = FactsGitHub()
    assert GF.refresh_facts(company, gh, budget_s=-1) == 0 and gh.asked == []


def test_s7_file_summaries_read_merged_pr_and_legacy_cache_independently(company, monkeypatch):
    with company.transaction() as c:
        # PR 10: merged PR first linked after merge (no paths_meta yet)
        assert F.save_pr(
            c, REPO, 10, {"state": "merged", "draft": False, "head_sha": HEAD, "base_sha": BASE}, F.version_now()
        )
        # PR 11: open PR with legacy paths_meta lacking `files` per-file totals
        assert F.save_pr(
            c, REPO, 11, {"state": "open", "draft": False, "head_sha": HEAD, "base_sha": BASE}, F.version_now()
        )
        assert GF.save_labels(c, REPO, 11, labels_at(F.version_now(), at=F._h().now()))
        legacy = {
            "version": F.version_now(),
            "read_at": NOW,
            "base_ref": "main",
            "base_sha": BASE,
            "head_sha": HEAD,
            "paths": ["src/legacy.py"],
            "paths_truncated": False,
            "dirty": False,
        }
        assert GF.save_paths(c, REPO, 11, legacy)
    monkeypatch.setattr(GF, "_DEMANDS", {})
    GF.register_demand("skips", lambda conn: [(REPO, 10), (REPO, 11)])
    # Open-PR `code_veto` facts_wanted stays empty (PR 10 is terminal, PR 11 already has fresh labels & paths)
    assert wanted(company) == []
    with company.read() as c:
        summaries = GF.file_summaries_wanted(c, F._h().now())
    assert [(s["number"], s["labels"], s["paths"]) for s in summaries] == [(10, False, True), (11, False, True)]
    gh = FactsGitHub()
    assert GF.refresh_facts(company, gh) == 2
    assert gh.asked == [("paths", 10), ("paths", 11)]
    with company.read() as c:
        assert "files" in GF.changed_paths(c, REPO, 10)
        assert "files" in GF.changed_paths(c, REPO, 11)


def test_facts_are_read_in_their_own_step_after_the_merge_queue_not_in_the_metadata_reread(company, monkeypatch):
    """S8: a slow facts read is no part of the PR re-read, and never delays the queue's calls (another lane)."""
    keys = [step.key for step in HB.STEPS]
    assert keys.index("pr_facts") == keys.index("source_actions") + 1
    assert HB.BY_KEY["pr_facts"].lane == HB.READS != HB.BY_KEY["source_actions"].lane

    def never(*args, **kwargs):
        raise AssertionError("facts read inside the metadata re-read")

    monkeypatch.setattr(GF, "refresh_facts", never)
    from backend.tests.helpers.fake_github import FakeGitHub

    F.refresh(company, FakeGitHub())


class PathsGitHub(FactsGitHub):
    """Labels as FactsGitHub reads them; paths as `files` gives them, with the base moving during the read when
    `moving`."""

    def __init__(self, files, moving=False):
        super().__init__()
        self.files, self.moving = files, moving

    def pr_paths(self, repo, number, sha):
        self.asked.append(("paths", number))
        pr = {"base": {"ref": "main", "sha": BASE}, "head": {"sha": sha}}
        after = {**pr, "base": {"ref": "main", "sha": "e" * 40}} if self.moving else pr
        return GF.pr_files_read_of(pr, after, self.files, sha)


@pytest.mark.parametrize(
    "gh",
    [
        PathsGitHub([{"filename": "src/a.py", "status": "modified"}], moving=True),  # the base moved during the read
        PathsGitHub({"message": "odd"}),  # a malformed answer
        PathsGitHub([{"status": "modified"}]),  # a partial entry with no path
    ],
    ids=["moved", "malformed", "partial"],
)
def test_a_paths_read_that_fell_short_fails_closed_and_is_read_again_after_a_backoff(company, monkeypatch, gh):
    """CodeRabbit on #5986: a transient shortfall is saved failing closed (truncated, vetoes) but stale, and the PR
    backs off and is read again; it is never kept as clean with no base."""
    open_prs(company, 1)
    monkeypatch.setattr(GF, "_DEMANDS", {})
    GF.register_demand("skips", lambda conn: [(REPO, 1)])
    GF.refresh_facts(company, gh)
    with company.read() as c:
        saved = F.pr(c, REPO, 1)
        assert saved[GF.PATHS]["paths_truncated"] is True and saved[GF.PATHS]["dirty"] is True
        assert GF.protected_veto(saved[GF.PATHS]) is True and GF.changed_paths(c, REPO, 1) is None
        assert saved[GF.RETRY]["failures"] == 1
    assert wanted(company) == []  # backed off: no thrash on every pass
    later = F._h().shift(F._h().now(), seconds=GF.RETRY_FIRST_S + 1)
    assert wanted(company, later) == [(1, False, True)]
    GF.refresh_facts(company, FactsGitHub(), later)  # a whole read clears it
    with company.read() as c:
        saved = F.pr(c, REPO, 1)
        assert (saved[GF.PATHS]["paths_truncated"], saved[GF.PATHS]["dirty"]) == (False, False)
        assert GF.RETRY not in saved


def test_a_pr_at_the_file_cap_saves_truncated_and_clean_and_burns_no_retries(company, monkeypatch):
    """A list cut at DIFF_FILES_MAX reads the same every time: it vetoes a skip, and is not read again until the PR
    changes."""
    open_prs(company, 1)
    monkeypatch.setattr(GF, "_DEMANDS", {})
    GF.register_demand("skips", lambda conn: [(REPO, 1)])
    many = [{"filename": f"src/{i}.py", "status": "modified"} for i in range(GF.DIFF_FILES_MAX)]
    gh = PathsGitHub(many)
    GF.refresh_facts(company, gh)
    with company.read() as c:
        saved = F.pr(c, REPO, 1)
        assert (saved[GF.PATHS]["paths_truncated"], saved[GF.PATHS]["dirty"]) == (True, False)
        assert GF.protected_veto(saved[GF.PATHS]) is True and GF.RETRY not in saved
    later = F._h().shift(F._h().now(), seconds=GF.RETRY_MAX_S + 1)
    assert [paths for _, _, paths in wanted(company, later)] == [False]  # labels go stale; the paths do not
