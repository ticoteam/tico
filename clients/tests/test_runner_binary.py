"""clients/runner_binary.py: the Rust runner binary that fits a checkout, found without the runner's shim."""

from clients import runner_binary as RB
from runner_support.version import RUNNER_VERSION


def fake_binary(path, version, build_id):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "#!/bin/sh\ncase \"$1\" in\n"
        f"  --version) echo 'tico-runner {version}' ;;\n  --build-id) echo '{build_id}' ;;\n  *) exit 2 ;;\nesac\n"
    )
    path.chmod(0o755)
    return path


def checkout(tmp_path, version):
    root = tmp_path / "checkout"
    (root / "runner-rs" / "src").mkdir(parents=True)
    (root / "runner-rs" / "src" / "main.rs").write_text("fn main() {}\n")
    (root / "runner_support").mkdir()
    (root / "runner_support" / "version.py").write_text(
        f'"""The runner\'s version."""\n\nRUNNER_VERSION = "{version}"\n'
    )
    return root


def test_the_version_is_read_from_the_line_the_runner_and_the_installer_read():
    assert RB.runner_version(RB.ROOT) == RUNNER_VERSION


def test_only_a_binary_of_the_checkouts_version_and_sources_is_ready(tmp_path):
    root = checkout(tmp_path, "9.1.0")
    old = fake_binary(tmp_path / "old" / "tico-runner", "9.0.0", RB.source_id(root))
    env = {"TICO_RUNNER_BIN": str(old)}
    assert RB.ready(env, root) is None and "is version 9.0.0, this checkout is 9.1.0" in RB.current(old, root)
    own = fake_binary(root / "runner-rs" / "target" / "release" / "tico-runner", "9.1.0", RB.source_id(root))
    assert RB.ready(env, root) == own
    (root / "runner-rs" / "src" / "main.rs").write_text("fn main() { run() }\n")  # the checkout moved on
    assert RB.ready(env, root) is None and "other runner-rs sources" in RB.current(own, root)


def test_a_release_tag_is_the_release_and_anything_else_is_none(tmp_path):
    def git(tag, code=0):
        return lambda argv, **kw: type("Done", (), {"stdout": tag + "\n", "returncode": code})()

    assert RB.checkout_release(tmp_path, run=git("v0.6.2")) == "0.6.2"
    assert RB.checkout_release(tmp_path, run=git("0.7.0-rc.1")) == "0.7.0-rc.1"
    assert RB.checkout_release(tmp_path, run=git("nightly")) == ""
    assert RB.checkout_release(tmp_path, run=git("", 128)) == ""
