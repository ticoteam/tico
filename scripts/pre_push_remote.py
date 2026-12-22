"""Check the outgoing commit on a disposable Actions runner before the branch exists there."""

import base64
import os
import re
import subprocess
import sys

import remote


def command(base, head):
    # The workflow checks out base with full history. Supply only the missing Git objects,
    # including commits, so diff-based checks see the exact HEAD even for a non-current branch.
    pack = subprocess.run(
        ["git", "pack-objects", "--threads=1", "--revs", "--thin", "--stdout"],
        input=f"{head}\n^{base}\n".encode(),
        capture_output=True,
        check=True,
    ).stdout
    payload = base64.b64encode(pack).decode("ascii")
    if len(payload) > 64000:
        raise SystemExit("pre-push: change exceeds the Actions dispatch limit. Split the push into smaller changes.")
    return [
        "bash",
        "-euo",
        "pipefail",
        "-c",
        f"""git update-ref refs/remotes/origin/main {remote.git("rev-parse", "origin/main")}
echo {payload} | base64 -d | git index-pack --stdin --fix-thin
git checkout --detach {head}
test "$(git rev-parse HEAD)" = {head}
bash scripts/check.sh""",
    ]


def main(repo, destination, *heads):
    # Actions inputs and artifacts can be public. Never send a fork's commits to the upstream repository.
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or destination.removesuffix(".git") not in (
        f"https://github.com/{repo}",
        f"git@github.com:{repo}",
        f"ssh://git@github.com/{repo}",
    ):
        raise SystemExit("pre-push: push URL does not match tico.prePushRepo. Refusing to upload commits.")
    os.environ["GH_REPO"] = f"github.com/{repo}"
    for ref in dict.fromkeys(heads):
        head = remote.git("rev-parse", "--verify", f"{ref}^{{commit}}")
        base = remote.git("merge-base", "origin/main", head)
        code, _ = remote.run(command(base, head), ref=base, setup="rust", minutes=15, pre_push_head=head)
        if code != 0:
            raise SystemExit(code if code is not None else remote.EX_NO_RESULT)


if __name__ == "__main__":
    main(*sys.argv[1:])
