"""A stand-in for the Gemini CLI, for the runner conformance suite (runner_support/tests/test_conformance.py).

`--version` answers as Gemini CLI 0.68.0, the oldest whose sessions the runner loads. `--acp` speaks ACP
(acp_agent.py) the way the generic host drives it from runner-rs/harnesses/gemini-cli.toml. Sessions live in $GEMINI_CLI_HOME, so a `session/load` of one this home never
saw fails the way the CLI does. A finished prompt reports usage whose input already holds the cached tokens."""

import os
import sys

from acp_agent import serve

GRANTED = (
    "ACME_API_KEY",
    "HUB_TOKEN",
    "HUB_API_URL",
    "HUB_BOT",
    "TICO_CRED_SOCKET",
    "GEMINI_API_KEY",
    "GEMINI_CLI_HOME",
    "GEMINI_CLI_SYSTEM_SETTINGS_PATH",
)


def main():
    if sys.argv[1:] == ["--version"]:
        print("0.68.0")
        return
    serve(
        "gemini",
        GRANTED,
        os.path.join(os.environ["GEMINI_CLI_HOME"], "fake-sessions"),
        lambda session: {"code": -32603, "message": f'Invalid session identifier "{session}"'},
        usage={"inputTokens": 10, "outputTokens": 2, "cachedReadTokens": 3, "totalTokens": 12},
    )


if __name__ == "__main__":
    main()
