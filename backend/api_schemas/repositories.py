# pyright: strict
"""The answers of the Repositories routes (backend/openapi_v2.py gathers them)."""

from ..api_contract import ref
from ._base import SCHEMAS, items, obj

SCHEMAS.update(
    {
        "Repository": obj(
            {
                "full_name": "s",
                "enabled": "b",
                "bot_repo": "b",
                "default_branch": "n",
                "setup_command": "n",
                "setup_source": "n",
                "reachable": "b",
                "last_seen_at": "n",
                "archived": {
                    "type": ["boolean", "null"],
                    "description": "Archived on GitHub at the last refresh; null before a refresh has seen it",
                },
            }
        ),
        # PUT /api/v2/repositories/{owner}/{repo}: the stored row as it is now, its switches as the 0 or 1 stored.
        "RepositoryRow": obj(
            {
                "id": "s",
                "full_name": "s",
                "enabled": {"enum": [0, 1]},
                "bot_repo": {"enum": [0, 1]},
                "default_branch": "n",
                "setup_command": "n",
                "setup_source": "n",
                "reachable": {"enum": [0, 1]},
                "last_seen_at": "n",
                "added_by": "n",
                "updated_at": "s",
                "github_id": {"type": ["integer", "null"]},
            }
        ),
        "RepositoryDefaults": obj({"new_bot_default": {"enum": ["own", "read", "all"]}}),
        "ProductRepositoryPreview": obj(
            {
                "org": "s",
                "name": "s",
                "repository": "s",
                "visibility": {"enum": ["private"]},
                "auto_init": {"enum": [False], "description": "Always false: the repository is made empty"},
                "capability": {"enum": ["available", "missing", "unknown", "not_installed", "not_connected"]},
                "capability_detail": "s",
            }
        ),
        "ProductRepositoryResult": obj(
            {
                "repository": "s",
                "html_url": "s",
                "visibility": {"enum": ["private"]},
                "auto_init": {"enum": [False]},
                "installation_access": {"enum": ["available", "owner_action_required", "unverified"]},
                "note": "s",
            },
            required=["repository", "html_url", "visibility", "auto_init", "installation_access", "note"],
            bot_access={
                "enum": ["write", "none"],
                "description": "Made by a bot: whether it was given write access to the new repository",
            },
        ),
        "RepositoryList": obj(
            {
                "repositories": items(ref("Repository")),
                "new_bot_default": {"enum": ["own", "read", "all"]},
                "github_connected": "b",
                "github_installed": "b",
            }
        ),
        "RepositoryClaim": obj(
            {
                "claimed": items(obj({"bot": "s", "repository": "s"})),
                "left": items(obj({"bot": "s", "repository": "s", "why": {"enum": ["shared", "chosen_only"]}})),
            }
        ),
        # The workflow options are present only when on; a request's access defaults to write.
        "RepositoryGrant": obj(
            {"full_name": "s", "access": {"enum": ["read", "write"]}, "run_workflows": "b", "edit_workflows": "b"},
            required=["full_name"],
        ),
        "BotRepositories": obj(
            {
                "mode": {"enum": ["own", "all", "chosen"]},
                "all_access": {"enum": ["read", "write"]},
                "chosen": items(ref("RepositoryGrant")),
                "all_repos": items(ref("TickedRepository")),
                # What All ticked repos covers by configuration, whether GitHub reaches it now or not.
                "all_ticked": items("s"),
                "effective": items(ref("RepositoryGrant")),
                # The reader may change it (PUT): the owner or an admin.
                "can_change": "b",
            }
        ),
        # Only the options that are on are present.
        "TickedRepository": obj(
            {"full_name": "s", "run_workflows": "b", "edit_workflows": "b"}, required=["full_name"]
        ),
    }
)
