"""A stand-in for Cursor's `cursor-agent`, for the runner conformance suite (runner_support/tests/test_conformance.py).

`--version` answers as 2026.09.28; `status` says it is logged in. `... acp` speaks ACP (acp_agent.py) the way the
generic host drives it from runner-rs/harnesses/cursor-agent.toml. Its prompt answers carry no usage, as Cursor's."""

import os
import sys

from acp_agent import serve

GRANTED = ("ACME_API_KEY", "HUB_TOKEN", "HUB_API_URL", "HUB_BOT", "TICO_CRED_SOCKET", "CURSOR_API_KEY")


def main():
    args = sys.argv[1:]
    if args == ["--version"]:
        print("2026.09.28-a1b2c3d")
        return
    if args == ["status"]:
        print("Logged in as ops@acme.invalid")
        return
    serve(
        "cursor",
        GRANTED,
        os.path.join(os.environ.get("HOME") or ".", ".fake-cursor-sessions"),
        lambda session: {"code": -32602, "message": "Session not found", "data": {"message": f"no chat {session}"}},
    )


if __name__ == "__main__":
    main()
