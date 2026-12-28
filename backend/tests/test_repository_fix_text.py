import json

from backend import bot_settings as BS
from backend.health import missing_repositories, repository_fix
from backend.store import H
from backend.tests.helpers.getting_started import add_bot, enrolled
from backend.tests.helpers.onboarding import environment  # noqa: F401


def test_a_checkout_without_its_instructions_is_not_told_to_clone_over_itself(api):
    """#647: a computer that holds a bot's checkout without AGENTS.md cannot take `gh repo clone` into that folder
    (git refuses a folder that is not empty). Health's fix sets the folder aside before the clone, except while
    the runner keeps it for live task worktrees (moving it would strand them); a computer with no checkout at all
    still gets the plain clone."""
    with api.app.state.store.transaction() as c:
        BS.write(c, "cpo", {"name": "cpo", "repo": "bot-cpo"})
        _, missing = repository_fix(c, "cpo", "Ana Mac", "org", "Missing bot repository")
        _, broken = repository_fix(
            c,
            "cpo",
            "Ana Mac",
            "org",
            "org/bot-cpo is checked out here but has no AGENTS.md: it has no upstream branch to fast-forward from",
        )
        _, held = repository_fix(
            c,
            "cpo",
            "Ana Mac",
            "org",
            "org/bot-cpo is checked out here but has no AGENTS.md: it has no upstream branch to fast-forward from; "
            "it has task worktrees (/w/tasks/t1/bot-cpo), so it is not replaced: finish or remove those tasks' "
            "worktrees first",
        )
    assert missing.startswith("Run `gh repo clone org/bot-cpo ") and "set-aside" not in missing, missing
    assert "`mv " in broken and ".set-aside" in broken and "gh repo clone org/bot-cpo" in broken, broken
    assert broken.index("`mv ") < broken.index("gh repo clone"), "the folder is set aside before the clone"
    assert "`mv " not in held and "gh repo clone" not in held, (
        "a checkout held by task worktrees is never moved by hand"
    )


def test_a_repository_still_being_downloaded_is_not_reported_missing(environment):
    """A computer downloading an agent's repository says so in its readiness: nobody has anything to do, so Health and
    Fleet Check name only the agents whose repository is really missing."""
    api = environment()
    runner = enrolled(api)
    said = {
        "ops": "Its repository org/bot-ops is being downloaded to this computer",
        "dev": "Could not clone org/bot-dev: Repository not found",
    }
    for bot in said:
        add_bot(api, bot)
    readiness = {
        "schema_version": 1,
        "bots": {bot: {"ready": False, "repository_present": False, "problems": [why]} for bot, why in said.items()},
    }
    with api.app.state.store.transaction() as c:
        for bot in said:
            c.execute("DELETE FROM assignments WHERE bot=?", (bot,))
            c.execute(
                "INSERT INTO assignments(bot,runner_id,generation,updated_at,updated_by) VALUES(?,?,1,?,'t')",
                (bot, runner, H.now()),
            )
        c.execute("UPDATE runner_states SET readiness=? WHERE runner_id=?", (json.dumps(readiness), runner))
        found = missing_repositories(c, {runner})
    assert [(bot, why) for bot, _, why in found] == [("dev", said["dev"])]
