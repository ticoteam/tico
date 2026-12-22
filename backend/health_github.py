# pyright: strict
"""Health's GitHub and repository checks: the token, the App's permissions (repository creation, workflows, release cuts, merge statuses, workflow edits), the GitHub writes a bot's access allows but its Claude Code settings deny, bot history that is not published or not backed up, and repositories a computer is missing or could not copy, with the fix for each.

health.py re-exports every name here, and the code reaches health's own helpers and imports through `_HE()` at call time, so a test that patches `health.<name>` still reaches it.
"""

from typing import Any, cast


# What health re-exports: the private ones too, which health itself and its callers use.
__all__ = [
    "PUBLISH_WARNING",
    "_unpublished",
    "_withheld",
    "_history_check",
    "missing_repositories",
    "failed_repository_copies",
    "repository_fix",
    "GITHUB_HEALTH",
    "token_failure",
    "_github",
    "_github_repo_create",
    "_github_workflows",
    "_app_lacks",
    "_github_release_cut",
    "_github_merge_ok",
    "_github_workflow_edits",
    "note_github_token",
    "DENIES_WARNING",
    "GITHUB_WRITES",
    "WRITE_VERBS",
    "harness_denies",
    "_harness_denies_check",
]


def _HE() -> Any:
    from . import health

    return cast(Any, health)


GITHUB_HEALTH = "github:token"


PUBLISH_WARNING = "GitHub history not published: "  # runner-rs/src/readiness_extra.rs


def _unpublished(c: Any, withheld: Any = ()):
    """Bots whose local history the runner could not give a GitHub repository (runner-rs/src/execute.rs `publish`),
    leaving out those whose repository Tico does not use (`withheld`): a computer may still report its last failure."""
    HE = _HE()
    return [(bot, why) for bot, why in HE._reported(c, HE.PUBLISH_WARNING) if bot not in withheld]


def _withheld(c: Any, settings: Any) -> Any:
    """{bot: why} for each bot whose history Tico does not back up to GitHub (repositories.home): the App is installed
    on chosen repositories and not the bot's, or another company made a repository with the bot's name."""
    HE = _HE()
    from .execution import _github_app, _repository_of  # pyright: ignore[reportPrivateUsage, reportUnknownVariableType] - untyped module
    from .repositories import Homes

    configs = {
        r["bot"]: r
        for r in c.execute(f"SELECT bot,{HE.BS.CONFIG} AS config,repo FROM bot_config bc {HE.BS.JOIN}")  # read once
    }
    bots = [r["id"] for r in c.execute("SELECT id FROM bots WHERE state<>'archived' ORDER BY id")]
    app, homes, out = (cast(Any, _github_app)(c),), cast(Any, Homes)(c), cast("dict[Any, Any]", {})
    for bot in bots:
        repository, owner = cast(Any, _repository_of)(c, settings, bot, configs.get, app)
        why = homes.why(owner, repository) if repository else ""
        if why:
            out[bot] = why
    return out


def _history_check(c: Any, withheld: Any):
    """One plain line for every bot whose history is kept on its computer only: never a line per bot, never an item
    for a person. Bots work as usual; only the backup is off."""
    HE = _HE()
    from .repositories import CHOSEN_ONLY, HOME_WORDS

    said = [HOME_WORDS[CHOSEN_ONLY]] if CHOSEN_ONLY in withheld.values() else []
    taken = sorted(HE._bot_name(c, bot) for bot, why in withheld.items() if why != CHOSEN_ONLY)
    if taken:
        said.append(
            "Agent history is not backed up to GitHub for "
            + ", ".join(taken[:3])
            + (f" and {len(taken) - 3} more" if len(taken) > 3 else "")
            + ": a repository with the agent's name was already there, made by someone else, so Tico leaves it alone"
        )
    # The line is the owner's and admins' (`full`): Claim says those repositories are this company's after all, as a
    # bot moved from another server's are (POST /api/v2/repositories/claim, `tico repo claim`).
    claim = [{**HE._fix("Claim"), "claim": True}] if taken else []
    return HE._check("bot_history", "Agent history", "info", ". ".join(said) + ".", claim)


def missing_repositories(c: Any, online_ids: Any):
    """(bot, computer, why) for the active bots whose online computer says it has no repository for them.
    `why` is the runner's own sentence naming the cause (not on GitHub, GitHub refused, a clone failed)."""
    HE = _HE()
    out: list[Any] = []
    rows = [
        r
        for r in c.execute(
            "SELECT a.bot,r.id,r.label FROM assignments a JOIN runners_with_state r ON r.id=a.runner_id "
            "JOIN bots b ON b.id=a.bot WHERE b.state='active' AND r.revoked_at IS NULL ORDER BY a.bot"
        )
        if r["id"] in online_ids
    ]
    HE.prime_runner_documents(c, (r["id"] for r in rows))
    for r in rows:
        report = (HE.runner_document(c, r["id"]).get("bots") or cast("dict[Any, Any]", {})).get(r["bot"])
        if isinstance(report, dict) and cast(Any, report).get("repository_present") is False:
            why = next(
                (p for p in cast(Any, report).get("problems") or cast("list[Any]", []) if "repositor" in p.lower()),
                "Missing agent repository",
            )
            out.append((r["bot"], r["label"], why))
    return out


def failed_repository_copies(c: Any, online_ids: Any):
    """(computer, repository, why) for the repositories an online computer could not copy to its workspace: the
    runner's own words, git's reason included, so nobody has to guess between access, network and disk."""
    from .repositories import computer_repositories  # pyright: ignore[reportUnknownVariableType] - untyped module

    # One registry scan for every computer, shared with the computer cards in this snapshot.
    by_repos = cast(Any, computer_repositories)(c)
    out: list[Any] = []
    for r in c.execute("SELECT id,label FROM runners WHERE revoked_at IS NULL ORDER BY label"):
        if r["id"] not in online_ids:
            continue
        rows = by_repos.get(r["id"])
        for row in cast(Any, rows) if isinstance(rows, list) else ():
            if isinstance(row, dict) and cast(Any, row).get("state") == "failed" and cast(Any, row).get("full_name"):
                out.append(
                    (
                        r["label"],
                        str(cast(Any, row)["full_name"]),
                        str(cast(Any, row).get("error") or "the copy failed")[:500],
                    )
                )
    return out


def repository_fix(c: Any, bot: Any, label: Any, github_owner: Any = "", why: Any = ""):
    """The original repository and the clone command on the computer that is missing it. When the runner's `why`
    says a checkout is there without its instructions file, a clone into it would fail: the fix says the runner
    clones it again by itself (runner-rs fetchrepo.heal_or_replace) and, for an older runner, to set the folder
    aside first."""
    HE = _HE()
    from .shared_bots import declared, follow  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .store import repo_url  # pyright: ignore[reportUnknownVariableType] - untyped module

    config = cast(Any, follow)(c, bot, cast(Any, declared)(c, bot))
    source = config.get("shared_from") or bot
    row = c.execute("SELECT repo FROM bot_config WHERE bot=?", (source,)).fetchone()
    repo = str(
        (row["repo"] if row else "")
        or config.get("repo")
        or "emp-"
        + (
            (config.get("name") if source == bot else (HE.H.bot(c, source) or cast("dict[Any, Any]", {})).get("slug"))
            or source
        )
    )
    app = c.execute("SELECT org FROM github_app WHERE id='app'").fetchone()
    address = cast(Any, repo_url)(repo, (app["org"] if app else "") or github_owner) or config.get("repo_url") or repo
    repository = str(address).rstrip("/").removesuffix(".git").removeprefix("https://github.com/")
    row = c.execute("SELECT runner_id FROM assignments WHERE bot=?", (bot,)).fetchone()
    report = (
        (
            (HE.runner_document(c, row[0]).get("bots") or cast("dict[Any, Any]", {})).get(bot)
            or cast("dict[Any, Any]", {})
        )
        if row
        else {}
    )
    path = report.get("repository") or "<projects>/" + repo.rstrip("/").split("/")[-1].removesuffix(".git")
    command = f"gh repo clone {HE.shlex.quote(repository)} {HE.shlex.quote(path)}"
    if "has task worktrees" in why:
        return repository, (
            f"The runner on {label} replaces it once the task worktrees named above are finished or removed; "
            f"moving the folder by hand would cut those tasks off from their work"
        )
    if "is checked out here but has no" in why:
        aside = f"mv {HE.shlex.quote(path)} {HE.shlex.quote(path + '.set-aside')}"
        return repository, (
            f"An up-to-date runner clones it again by itself at its next check and keeps the old copy beside it; "
            f"if this stays, update the runner on {label}, or run `{aside}` then `{command}` there (nothing is deleted)"
        )
    return repository, f"Run `{command}` on {label}, or ask Agent Ops"


def token_failure(c: Any):
    """{"message", "action"} when the GitHub App itself failed to issue a token in the last day and has not
    succeeded since, else None. A row without an action predates App-only recording (0.2.21 also wrote a bot's
    own missing repository here), so it is not this."""
    HE = _HE()
    health = c.execute(
        "SELECT last_succeeded_at,last_error,detail FROM service_health WHERE service=?", (HE.GITHUB_HEALTH,)
    ).fetchone()
    if not (health and health["last_error"]):
        return None
    try:
        detail = HE.json.loads(health["detail"] or "{}")
    except ValueError:
        return None
    # last_error holds the message; when it failed is detail's failed_at (a row without one predates it).
    failed_at = str(detail.get("failed_at") or "")
    if not (
        failed_at > HE.H.shift(HE.H.now(), hours=-HE.RECENT_HOURS) and failed_at > (health["last_succeeded_at"] or "")
    ):
        return None
    return (
        {"message": str(detail.get("message") or ""), "action": str(detail["action"])} if detail.get("action") else None
    )


def _github(c: Any, github: Any, settings: Any):
    """Not connected is "info" while the team has no bot of its own (getting_started.own_bots) at work, and "warn" once
    it has one: the built-in bots come with every install, so the warning waits for a bot someone made, and a planned
    one (a new company's live seats, until Agent Ops sets them up) keeps nothing yet."""
    HE = _HE()
    from . import stage_inputs
    from .github_app import account_word  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .item_sources import github as GS

    row = github.row(c) if github else None
    failure = HE.token_failure(c) if row else None
    fix = HE._fix("Open GitHub", "#/tools/github")
    if not row:
        planned = {row[0] for row in c.execute("SELECT id FROM bots WHERE state='planned'")}
        bots = [bot for bot in HE.own_bots(c, settings) if bot not in planned]
        return HE._check(
            "github",
            "GitHub",
            "warn" if bots else "info",
            "Not connected. Agents' files and memory are only on their computers, with no backup.",
            [HE._fix("Connect GitHub", "#/tools/github")],
        )
    if not row["installation_id"]:
        return HE._check(
            "github",
            "GitHub",
            "warn",
            f"The app is created but not installed on your {cast(Any, account_word)(row)}.",
            [fix],
        )
    if failure is not None:
        return HE._check(
            "github",
            "GitHub",
            "bad",
            "GitHub would not give an agent a token in the last day"
            + (": " + failure["message"] if failure["message"] else "."),
            [fix],
        )
    if not GS.in_use(c) and stage_inputs.builds_code(c):
        # Nov 22: an "All repositories" install puts none In use, so a Builder had nowhere to write. Filed for Agent Ops
        # (check_health); no task pauses on it for a person (item_sources.github.CHOOSE).
        return HE._check(
            "github",
            "GitHub",
            "warn",
            f"Connected to {row['org']}, but no repository is in use, so the Builder has nowhere to write.",
            [HE._fix(GS.CHOOSE, GS.CHOOSE_AT)],
        )
    return HE._check("github", "GitHub", "ok", f"Connected to {row['org']}.")


def _github_repo_create(c: Any, github: Any):
    """An App without Administration (write) cannot create bot repositories, so every new bot stops for a person. A personal
    account also needs the owner's authorization for the empty repositories Tico creates there. The stored flag follows the
    installation's live permission whenever Tico asks GitHub, so this reads no network."""
    HE = _HE()
    from urllib.parse import urlencode

    from .github_app import PERSONAL, account_kind, links  # pyright: ignore[reportUnknownVariableType] - untyped module

    row = github.row(c) if github else None
    if not row:
        return None
    if cast(Any, account_kind)(row) == PERSONAL and row["administration"] and not github.user_authorized(c):
        return HE._check(
            "github_repo_create",
            "GitHub can't create agent repositories",
            "warn",
            f"Tico can't create agent repositories on {row['org']} until you authorize it.",
            [HE._fix("Authorize Tico", "#/tools/github")],
        )
    if row["administration"]:
        return None

    word = "account" if cast(Any, account_kind)(row) == PERSONAL else "organisation"
    summary = (
        "Agents that Agent Ops builds cannot get a GitHub repository: the GitHub App lacks Administration (write). "
        f"Let Agent Ops create repositories (turn on Administration for the app, then accept it for the {word}), "
        "or create each agent's repository yourself as an empty private repository."
    )
    create_url = "https://github.com/new?" + urlencode({"owner": row["org"], "visibility": "private"})
    return HE._check(
        "github_repo_create",
        "GitHub can't create agent repositories",
        "warn",
        summary,
        [
            HE._fix("Let Agent Ops create repositories", cast(Any, links)(row)["permissions_url"]),
            HE._fix("Create a repository", create_url),
            HE._fix("Open GitHub settings", "#/tools/github"),
        ],
    )


def _github_workflows(c: Any, github: Any):
    """A write grant an Owner or admin let run workflows gets a token with Actions: write only once the installation
    has accepted it. The token request records what the installation last said, so this reads no network."""
    HE = _HE()
    from .github_app import links  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .repositories import workflows_refused, workflows_waiting  # pyright: ignore[reportUnknownVariableType] - untyped module

    connected = bool(github and github.row(c))
    if waiting := cast(Any, workflows_waiting)(c) if connected else cast("list[Any]", []):
        return HE._check(
            "github_workflows",
            "Agents can't run workflows yet",
            "warn",
            "These agents may run workflows but get only the ordinary write token: the GitHub App's Actions "
            "permission is not Read and write on the installation. Set it in the App's permissions, then "
            "accept it for the organisation. Waiting: "
            + ", ".join(waiting[:3])
            + ("." if len(waiting) <= 3 else f"; and {len(waiting) - 3} more."),
            [
                HE._fix("Change the App's permissions", cast(Any, links)(github.row(c))["permissions_url"]),
                HE._fix("Open GitHub settings", "#/tools/github"),
            ],
        )
    if refused := cast(Any, workflows_refused)(c) if connected else cast("list[Any]", []):
        # The installation reports Actions: Read and write, so the setting is not the cause and is not offered.
        return HE._check(
            "github_workflows",
            "GitHub refused workflow tokens",
            "warn",
            "These agents may run workflows but get only the ordinary write token: GitHub refused a token "
            "with Actions: write although the installation reports it. Tico asks again after a minute; "
            "if this stays, check the installation's repository access and the organisation's Actions "
            "policy on GitHub. Refused: "
            + ", ".join(refused[:3])
            + ("." if len(refused) <= 3 else f"; and {len(refused) - 3} more."),
            [HE._fix("Open GitHub settings", "#/tools/github")],
        )
    return None


def _app_lacks(c: Any, permission: Any, refused_since: Any = None):
    """Whether the GitHub App's installation lacks `permission` at write: what GitHub last reported
    (github_app.PERMISSIONS_SEEN), unless GitHub refused for want of it (at `refused_since`) after that report, or there
    is none yet. Reads no network."""
    from .github_app import PERMISSIONS_SEEN, permission_seen  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .repositories import metadata  # pyright: ignore[reportUnknownVariableType] - untyped module

    seen = cast(Any, permission_seen)(c, permission)
    seen_at = str(cast(Any, metadata)(c, PERMISSIONS_SEEN).get("at") or "")
    if refused_since and (seen is None or seen_at <= refused_since):
        return True
    return seen is not None and seen != "write"


def _github_release_cut(c: Any, github: Any):
    """Tico cuts a release when the Release Owner asks (item_sources/github_release.py), with a token naming Actions:
    write (a release workflow) or Contents: write (a tag). Only a person can grant that permission, so say so plainly,
    while it is true and matters: a pipeline's In a release is set to a way that needs a permission the installation
    lacks (as GitHub last reported it, or as it last refused an ask of that way), and a task waits in that stage now.
    It clears once the permission is there, the setting is cleared or changed, or no task waits any more (its release
    came). Reads what Tico recorded, no network."""
    HE = _HE()
    from .github_app import links  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .item_sources import github_release as GR

    row = github.row(c) if github else None
    if not row:
        return None
    needs = {"workflow": ("actions", GR.MISSING_ACTIONS), "tag": ("contents", GR.MISSING_CONTENTS)}
    waiting: dict[Any, Any] = {}  # kind -> {stage name: tasks waiting there}
    for settings, stage_id, stage in c.execute(
        "SELECT r.settings, s.id, s.name FROM requirements r JOIN stages s ON s.id = r.stage_id "
        "JOIN pipelines p ON p.id = s.pipeline_id WHERE r.withdrawn_at IS NULL AND r.kind='item' AND r.source=? "
        "AND r.condition='in_release' AND s.retired_at IS NULL AND p.retired_at IS NULL",
        (GR.SOURCE,),
    ).fetchall():
        try:
            how = GR.way(HE.json.loads(settings or "{}") or cast("dict[Any, Any]", {}))
        except (TypeError, ValueError, AttributeError):
            how = None
        if how is None:
            continue
        count = c.execute(
            "SELECT count(*) FROM tasks t JOIN visits v ON v.task_id = t.id AND v.left_at IS NULL "
            "WHERE v.stage_id=? AND t.status='open'",
            (stage_id,),
        ).fetchone()[0]
        if count:
            places = waiting.setdefault(how[0], {})
            places[stage] = places.get(stage, 0) + count
    lines: list[Any] = []
    for kind, places in sorted(waiting.items()):
        permission, missing = needs[kind]
        refused = c.execute(
            "SELECT updated_at, last_error FROM effects WHERE source=? AND action=? AND kind='act' "
            "AND state IN ('done', 'failed') AND pinned LIKE ? ORDER BY updated_at DESC, rowid DESC LIMIT 1",
            (GR.SOURCE, GR.RELEASE, kind + ":%"),
        ).fetchone()
        since = str(refused[0]) if refused and str(refused[1] or "").startswith(GR.MISSING) else None
        if not HE._app_lacks(c, permission, since):
            continue
        total = sum(places.values())
        where = " and ".join(sorted(places))
        lines.append(
            f"{missing}. Until then {total} {'task' if total == 1 else 'tasks'} in {where} "
            f"{'waits' if total == 1 else 'wait'} for a release Tico can't cut"
        )
    if not lines:
        return None
    return HE._check(
        "github_release_cut",
        "Tico can't cut releases",
        "warn",
        ". ".join(lines) + ".",
        [
            HE._fix("Change the App's permissions", cast(Any, links)(row)["permissions_url"]),
            HE._fix("Open GitHub settings", "#/tools/github"),
        ],
    )


def _github_merge_ok(c: Any, github: Any):
    """Tico's Merge stage posts its `tico/merge-ok` check run on each pull request it queues, and on each merge queue
    group (item_sources/github.py), with the server's own Checks: write token. Without it nothing is posted, so a
    ruleset that requires the check refuses the merge. One line, while a pipeline queues pull requests and the
    installation, as GitHub last reported it, lacks Checks: write. Reads no network."""
    HE = _HE()
    from .github_app import links  # pyright: ignore[reportUnknownVariableType] - untyped module

    row = github.row(c) if github else None
    if not row:
        return None
    queues = c.execute(
        "SELECT 1 FROM stages s JOIN pipelines p ON p.id = s.pipeline_id WHERE s.retired_at IS NULL "
        "AND p.retired_at IS NULL AND json_valid(s.on_enter) AND json_extract(s.on_enter, '$.act') = 'github.queue' "
        "LIMIT 1"
    ).fetchone()
    if not queues or not HE._app_lacks(c, "checks"):
        return None
    return HE._check(
        "github_merge_ok",
        "Tico can't post its merge check",
        "warn",
        "Tico's GitHub App lacks Checks: write, so Tico posts no tico/merge-ok check on the pull requests it queues, "
        "and a ruleset that requires that check refuses their merge. A person sets Checks to Read and write in the "
        "App's permissions on GitHub and accepts the change for the installation.",
        [
            HE._fix("Change the App's permissions", cast(Any, links)(row)["permissions_url"]),
            HE._fix("Open GitHub settings", "#/tools/github"),
        ],
    )


def _github_workflow_edits(c: Any, github: Any):
    """`_github_workflows` for write grants an Owner or admin let edit workflow files: their token carries Workflows:
    write only once the installation has accepted it."""
    HE = _HE()
    from .github_app import links  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .repositories import workflows_refused, workflows_waiting  # pyright: ignore[reportUnknownVariableType] - untyped module

    connected = bool(github and github.row(c))
    if waiting := cast(Any, workflows_waiting)(c, 'edit_workflows') if connected else cast("list[Any]", []):
        return HE._check(
            "github_workflow_edits",
            "Agents can't edit workflow files yet",
            "warn",
            "These agents may edit workflow files but get only the ordinary write token: the GitHub App's "
            "Workflows permission is not Read and write on the installation. Set it in the App's "
            "permissions, then accept it for the organisation. Waiting: "
            + ", ".join(waiting[:3])
            + ("." if len(waiting) <= 3 else f"; and {len(waiting) - 3} more."),
            [
                HE._fix("Change the App's permissions", cast(Any, links)(github.row(c))["permissions_url"]),
                HE._fix("Open GitHub settings", "#/tools/github"),
            ],
        )
    if refused := cast(Any, workflows_refused)(c, 'edit_workflows') if connected else cast("list[Any]", []):
        return HE._check(
            "github_workflow_edits",
            "GitHub refused workflow-editing tokens",
            "warn",
            "These agents may edit workflow files but get only the ordinary write token: GitHub refused a "
            "token with Workflows: write although the installation reports it. Tico asks again after a "
            "minute; if this stays, check the installation's repository access on GitHub. Refused: "
            + ", ".join(refused[:3])
            + ("." if len(refused) <= 3 else f"; and {len(refused) - 3} more."),
            [HE._fix("Open GitHub settings", "#/tools/github")],
        )
    return None


def note_github_token(store: Any, error: Any = None, action: Any = ""):
    """Called around minting a GitHub token so the page can say the last attempt failed. Only a failure of the
    App itself belongs here (its key, installation or permissions), with what to do about it; a bot whose
    repository is not on GitHub yet is that bot's readiness problem."""
    HE = _HE()
    now = HE.H.now()
    detail = HE.json.dumps({"message": error, "action": action, "failed_at": now}) if error else None
    with store.read() as c:
        current = c.execute(
            "SELECT last_error,detail FROM service_health WHERE service=?", (HE.GITHUB_HEALTH,)
        ).fetchone()
        if error and current and current["last_error"] == error:
            try:
                seen = HE.json.loads(current["detail"] or "{}")
            except ValueError:
                seen: dict[Any, Any] = {}
            # The same failure is rewritten at most hourly, so one that keeps happening stays recent.
            if seen.get("action") == action and str(seen.get("failed_at") or "") > HE.H.shift(now, hours=-1):
                return
        elif not error and (not current or not current["last_error"] and (current["detail"] or "{}") in ("{}", "")):
            return
    with store.transaction() as c:
        if error:
            c.execute(
                "INSERT INTO service_health(service,last_succeeded_at,last_error,detail) VALUES(?,NULL,?,?) "
                "ON CONFLICT(service) DO UPDATE SET last_error=excluded.last_error,detail=excluded.detail",
                (HE.GITHUB_HEALTH, error, detail),
            )
        else:  # only a recovery is written, so a healthy turn costs no extra write
            # The failure's message goes too, so nothing reads an old failure after a recovery.
            c.execute(
                "UPDATE service_health SET last_succeeded_at=?,last_error=NULL,detail='{}' WHERE service=? "
                "AND (last_error IS NOT NULL OR detail<>'{}')",
                (now, HE.GITHUB_HEALTH),
            )


DENIES_WARNING = "Claude Code settings deny: "  # runner-rs/src/readiness_extra.rs


# GitHub writes a bot's access may allow: the command, and the `can` verbs (backend/bot_tools.py) that allow it.
# Only a push: write access to a repository is given for pushing, and says nothing about whether the bot's work opens,
# edits or comments on pull requests or issues. A Release Owner given write to push fixes in Merge denies `gh pr create`
# on purpose, because Tico queues and merges the pull request itself. Whether a bot needs a `gh` command is what its
# AGENTS.md asks for, which the computer compares with the same denies (Health "Claude Code permissions").
GITHUB_WRITES = (("git push", ("write",)),)


WRITE_VERBS = {"write", "pull_requests", "issues"}


def harness_denies(c: Any, settings: Any, unread: list[Any] | None = None) -> Any:
    """(bot, command, repositories) for each GitHub write in GITHUB_WRITES (a push) a bot's access allows on a
    repository other than its own but its Claude Code settings deny. Its own repository is left out, so a bot that
    only reads keeps its denies. A bot that denies no such write is not asked for its tools; one that does and whose
    tools could not be read is skipped, and added to `unread` when given."""
    HE = _HE()
    from .bot_tools import listing, prime_state  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .github_app import repo_of  # pyright: ignore[reportUnknownVariableType] - untyped module
    from .repositories import Reads

    denied: list[Any] = []  # (bot, its denied writes)
    for bot, rest in HE._reported(c, HE.DENIES_WARNING, limit=500):
        prefixes = [p.strip() for p in rest.split(",") if p.strip()]
        writes = [w for w in HE.GITHUB_WRITES if any(w[0] == p or w[0].startswith(p + " ") for p in prefixes)]
        if writes:
            denied.append((bot, writes))
    if not denied:
        return []
    bots = sorted({bot for bot, _ in denied})
    # Every bot's configuration, computer, pending requests and tool access, read once for all of them. A failure
    # here falls back to the per-bot path, where each bot's own failure is skipped as it was before.
    try:
        cast(Any, prime_state)(c, bots)
        reads = Reads(c, bots)
    except Exception:
        reads = None
    configs: dict[Any, Any] = {}
    for part in HE.H.chunks(bots):
        configs.update(
            (r["bot"], r)
            for r in c.execute(
                f"SELECT bot,repo,{HE.BS.CONFIG} AS config FROM bot_config bc {HE.BS.JOIN} WHERE bot IN ({','.join('?' * len(part))})",
                part,
            )
        )
    out: list[Any] = []
    for bot, writes in denied:
        try:
            tools = cast(Any, listing)(c, settings, bot, reads=reads)["tools"]
        except Exception:
            if unread is not None and bot not in unread:
                unread.append(bot)
            continue
        row = configs.get(bot)
        own = (
            str(
                cast(Any, repo_of)(
                    (row["repo"] if row else "")
                    or "bot-" + (HE.H.bot(c, bot) or cast("dict[Any, Any]", {})).get("slug", bot),
                    "owner",
                )
                or ""
            )
            .split("/")[-1]
            .lower()
        )
        mode = HE.H._json(row["config"] if row else None, {}).get("repo_access_mode", "own")
        github = [
            t
            for t in tools
            if str(t.get("service") or "").lower() in ("github", "github-app")
            and t.get("id") != "repo"
            and "own repository" not in str(t.get("detail") or "")
            and str((t.get("scope") or cast("dict[Any, Any]", {})).get("repo") or t.get("identity") or "")
            .split("/")[-1]
            .lower()
            != own
        ]
        declared = [t for t in github if not str(t.get("id") or "").startswith("github-extra-")]
        reads_only = not any(HE.WRITE_VERBS & set(t.get("can") or cast("list[Any]", [])) for t in declared)
        # Write on every repository ('all', write by default) says nothing about this bot; a repository a person
        # chose for it with write does. A bot.yaml declaring no GitHub write means its denies are intended.
        granted = [t for t in github if t in declared or mode == "chosen" or not reads_only]
        for command, verbs in writes:
            repos = sorted(
                {
                    str((t.get("scope") or cast("dict[Any, Any]", {})).get("repo") or t.get("identity") or "")
                    for t in granted
                    if set(verbs) & set(t.get("can") or cast("list[Any]", []))
                }
                - {""}
            )
            if repos:
                out.append((bot, command, repos))
    return out


def _harness_denies_checks(c: Any, settings: Any) -> list[Any]:
    """The Harness permissions rows: a warning for the denies found, and a Can't tell row naming the bots whose tools
    could not be read, so a failed read never leaves the page saying every part is fine."""
    HE = _HE()
    unread: list[Any] = []
    rows = HE.harness_denies(c, settings, unread)
    out: list[Any] = []
    if unread:
        names = sorted(HE._bot_name(c, bot) for bot in unread)
        who = HE._listing(names) if len(names) <= 2 else f"{names[0]} and {len(names) - 1} more"
        out.append(
            HE._check(
                "harness_unread",
                "Harness permissions",
                "unknown",
                f"Could not read the tools of {who}.",
                [HE._fix("Open agents", "#/settings", "bots")],
            )
        )
    if denies := _harness_denies_check(c, rows):
        out.append(denies)
    return out


def _harness_denies_check(c: Any, rows: Any):
    HE = _HE()
    if not rows:
        return None
    by_bot: dict[Any, Any] = {}
    for bot, command, repos in rows:
        by_bot.setdefault(bot, (cast("list[Any]", []), cast("set[Any]", set())))[0].append(command)
        by_bot[bot][1].update(repos)
    lines = [
        f"{HE._bot_name(c, bot)} may write to {', '.join(sorted(repos)[:2])}{' and more' if len(repos) > 2 else ''}, "
        f"but its Claude Code settings deny {', '.join(commands)}"
        for bot, (commands, repos) in sorted(by_bot.items())
    ]
    return HE._check(
        "harness_denies",
        "Harness permissions",
        "warn",
        "; ".join(lines[:3])
        + ("" if len(lines) <= 3 else f"; and {len(lines) - 3} more")
        + ". Its work stops there. Remove the deny from .claude/settings.json in its repository, "
        "or take away the access.",
        [HE._fix("Open agents", "#/settings", "bots")],
    )
