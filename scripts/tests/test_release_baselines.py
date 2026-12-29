"""Published releases as the contract checks read them (scripts/release_baselines.py), from a stand-in for GitHub."""

import io
import json
import urllib.error

import pytest

from scripts import release_baselines as RB


class GitHub:
    """Answers urlopen from {url: bytes or an HTTP status}, and keeps each request."""

    def __init__(self, monkeypatch, answers):
        self.answers, self.requests = answers, []
        monkeypatch.setattr(RB.urllib.request, "urlopen", self.open)

    def open(self, request, timeout):
        assert timeout
        self.requests.append(request)
        answer = self.answers.get(request.full_url, 404)
        if isinstance(answer, int):
            raise urllib.error.HTTPError(request.full_url, answer, "no", {}, io.BytesIO(b""))
        return io.BytesIO(answer)


API = "https://api.github.com/repos/ticoteam/tico/"
LIST = API + "releases?per_page=100&page=1"


def release(tag, *assets, **more):
    named = [
        {
            "name": a,
            "url": "https://api.acme.example/%s/%s" % (tag, a),
            "browser_download_url": "https://web.acme.example/%s/%s" % (tag, a),
        }
        for a in assets
    ]
    return {"tag_name": tag, "draft": False, "prerelease": False, "assets": named, **more}


def contract(version, wire=1):
    return json.dumps({"version": version, "wire": {"n": wire}, "requests": {}}).encode()


def github(token=""):
    return RB.GitHubReleases(token=token, sleep=lambda seconds: None)


def test_a_repository_without_a_release_on_the_line_is_a_bootstrap(monkeypatch):
    listed = [release("v0.7.1", draft=True), release("v0.7.1-rc.1", prerelease=True), release("v0.6.615")]
    GitHub(monkeypatch, {LIST: json.dumps(listed).encode()})
    assert RB.runner_window(github(), (0, 6, 458), 15, line=(0, 7)).bootstrap
    assert RB.latest_api(github()).bootstrap


def test_the_window_is_fetched_once_per_release_and_the_token_never_follows_a_redirect(monkeypatch):
    listed = [release("v0.7.%d" % n, RB.RUNNER_ASSET) for n in (2, 1, 0)]
    answers = {
        "https://api.acme.example/v0.7.%d/%s" % (n, RB.RUNNER_ASSET): contract("0.7.%d" % n, wire=n // 2)
        for n in range(3)
    }
    hub = GitHub(monkeypatch, {LIST: json.dumps(listed).encode(), **answers})
    found = RB.runner_window(github("secret"), (0, 6, 458), 15, line=(0, 7)).baselines
    assert [b.versions for b in found] == [("0.7.0", "0.7.1"), ("0.7.2",)]
    assert len(hub.requests) == 4
    for request in hub.requests:
        assert request.unredirected_hdrs["Authorization"] == "Bearer secret"
        assert "Authorization" not in request.headers


@pytest.mark.parametrize("answer", [404, 403, 503, b"not json", contract("0.7.9")])
def test_a_release_whose_contract_cannot_be_read_is_an_error_never_a_pass(monkeypatch, answer):
    listed = [release("v0.7.0", RB.RUNNER_ASSET)]
    GitHub(
        monkeypatch, {LIST: json.dumps(listed).encode(), "https://web.acme.example/v0.7.0/" + RB.RUNNER_ASSET: answer}
    )
    with pytest.raises(RB.BaselineError):
        RB.runner_window(github(), (0, 6, 458), 15, line=(0, 7))


@pytest.mark.parametrize("status", [403, 404, 503])
def test_a_release_list_that_cannot_be_read_is_an_error_never_a_bootstrap(monkeypatch, status):
    GitHub(monkeypatch, {LIST: status})
    for read in (lambda: RB.runner_window(github(), (0, 6, 458), 15), lambda: RB.latest_api(github())):
        with pytest.raises(RB.BaselineError):
            read()


def test_the_api_is_compared_with_the_release_marked_latest(monkeypatch):
    listed = [release("v0.7.%d" % n, RB.API_ASSET) for n in (2, 1)]
    paths = {
        "https://web.acme.example/v0.7.%d/%s" % (n, RB.API_ASSET): json.dumps({"paths": {"n": n}}).encode()
        for n in (1, 2)
    }
    hub = GitHub(monkeypatch, {LIST: json.dumps(listed).encode(), **paths})
    hub.answers[API + "releases/latest"] = json.dumps(listed[1]).encode()
    assert RB.latest_api(github()).baselines[0].versions == ("0.7.1",)
    # None marked latest, or still one of the line before this repository's first: the newest.
    for latest in (404, json.dumps(release("v0.6.615")).encode()):
        hub.answers[API + "releases/latest"] = latest
        assert RB.latest_api(github()).baselines[0].versions == ("0.7.2",)


def test_a_release_publishes_what_the_window_reads_back(tmp_path):
    asset = tmp_path / "0.7.3" / RB.RUNNER_ASSET
    assert RB.main(["runner-contract", "--version", "v0.7.3", "--output", str(asset)]) == 0
    [found] = RB.runner_window(RB.LocalReleases(tmp_path), (0, 6, 458), 15, line=(0, 7)).baselines
    assert found.versions == ("0.7.3",) and found.document["wire"]["endpoints"] and found.document["requests"]["$defs"]
