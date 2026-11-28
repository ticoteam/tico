"""A stand-in for GitHub's `copilot`, for the runner conformance suite (runner_support/tests/test_conformance.py).

`--version` answers as Copilot 1.0.117 does. `--acp ...` speaks ACP (acp_agent.py) the way the generic host drives it
from runner-rs/harnesses/copilot.toml. Its prompt answers carry no usage. A load of a session it never made fails as
Copilot's does (-32603, session not found)."""

import os
import sys

from acp_agent import serve

GRANTED = (
    "ACME_API_KEY",
    "HUB_TOKEN",
    "HUB_API_URL",
    "HUB_BOT",
    "TICO_CRED_SOCKET",
    "COPILOT_GITHUB_TOKEN",
    "COPILOT_HOME",
    "COPILOT_AUTO_UPDATE",
    "COPILOT_DISABLE_LOGIN_SHELL_ENV",
)


def main():
    args = sys.argv[1:]
    if args == ["--version"]:
        print("GitHub Copilot CLI 1.0.117.\nRun 'copilot update' to check for updates.")
        return
    serve(
        "copilot",
        GRANTED,
        os.path.join(os.environ.get("HOME") or ".", ".fake-copilot-sessions"),
        lambda session: {"code": -32603, "message": f"Session not found: {session}"},
    )


if __name__ == "__main__":
    main()
