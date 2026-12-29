"""`tico compute`: what the command line sends, and the files it packs and saves."""

import base64
import io
import tarfile

import pytest

from clients import hubcli
from clients.commands import compute


class Client:
    def __init__(self, answer=None):
        self.answer, self.sent = answer or {}, []

    def post(self, path, body, key=None):
        self.sent.append((path, body))
        return self.answer

    def get(self, path, **query):
        self.sent.append((path, query))
        return self.answer


def call(client, *words):
    args = hubcli.parser().parse_args(["compute", *words])
    return args._spec.call(client, args)


def test_run_sends_the_command_as_typed_with_its_folder(tmp_path):
    (tmp_path / "count.py").write_text("print(1)")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("private")
    client = Client()
    call(client, "run", "--memory", "4", "--files", str(tmp_path), "--", "python3", "count.py", "two words", "--fast")
    ((path, body),) = client.sent
    assert path == "compute/jobs" and body["memory_gb"] == 4
    assert body["command"] == "python3 count.py 'two words' --fast"
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(body["files_base64"]))) as tar:
        assert [m.name for m in tar.getmembers() if m.isfile()] == ["./count.py"]
    call(client, "run", "a | b > $OUT/c")
    assert client.sent[-1][1] == {"command": "a | b > $OUT/c"}
    call(client, "run", "--docker", "docker ps")
    assert client.sent[-1][1] == {"command": "docker ps", "docker": True}


def test_get_saves_the_files_and_refuses_a_path_outside_the_folder(tmp_path):
    def archive(name):
        held = io.BytesIO()
        with tarfile.open(fileobj=held, mode="w:gz") as tar:
            entry = tarfile.TarInfo(name)
            entry.size = 2
            tar.addfile(entry, io.BytesIO(b"42"))
        return Client({"output_base64": base64.b64encode(held.getvalue()).decode()})

    out = tmp_path / "out"
    assert call(archive("total.txt"), "get", "j1", "--out", str(out))["files"] == ["total.txt"]
    assert (out / "total.txt").read_text() == "42"
    with pytest.raises(tarfile.FilterError):
        call(archive("../escape.txt"), "get", "j1", "--out", str(out))
    assert not (tmp_path / "escape.txt").exists()


def test_the_other_commands_and_a_folder_too_large(tmp_path, monkeypatch):
    client = Client()
    for words in (("list",), ("show", "j1"), ("stop", "j1")):
        call(client, *words)
    assert [path for path, _ in client.sent] == ["compute/jobs", "compute/jobs/j1", "compute/jobs/j1/stop"]
    monkeypatch.setattr(compute, "FILES_MAX", 10)
    with pytest.raises(ValueError, match="10 MB"):
        compute.packed(tmp_path)
    with pytest.raises(ValueError, match="not a folder"):
        compute.packed(tmp_path / "none")


def test_move_sends_only_what_was_asked_for():
    client = Client()
    call(client, "move", "--disk", "80", "--about", "A big build")
    assert client.sent == [("compute/moves", {"disk_gb": 80.0, "about": "A big build"})]
