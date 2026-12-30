"""Where the Agent Tools key may go, and what is said when it is missing or the answer is unusable. No real network."""

import io
import json
import types

import pytest

from backend import judge as BJ, outbound_social
from backend.system_routines import fallback_words
from backend.tests.helpers.api import put
from clients import gateway as G, judge as J

URL = "https://gateway.acme.example"
QUESTIONS = {"spam": {"type": "noul", "instructions": "Is it spam?"}}


def never(*args, **kwargs):
    raise AssertionError("nothing may be sent")


def test_the_key_never_goes_to_an_address_that_is_not_a_url():
    with pytest.raises(ValueError, match="Agent Tools URL is not a URL"):
        G.safe_base("https://gateway.acme.example:notaport")


def test_a_decision_needs_a_key_and_an_object_for_an_answer():
    with pytest.raises(J.JudgeError) as missing:
        J.gateway("", URL)
    assert missing.value.code == "unconfigured"
    with pytest.raises(J.JudgeError) as shape:
        J.gateway("key", URL, opener=lambda request, timeout: io.BytesIO(b"[]"))({"subject": "hi"}, QUESTIONS)
    assert shape.value.code == "shape"


@pytest.mark.parametrize("key, url", [("", URL), ("key", "http://gateway.acme.example")])
def test_writing_sends_nothing_without_a_key_or_to_a_plain_http_address(key, url):
    with pytest.raises(J.JudgeError) as refused:
        J.gateway_writer(lambda: key, url, "m-1", opener=never)("system", "user")
    assert refused.value.code == "unconfigured"


def test_a_check_with_no_saved_key_is_unconfigured(api):
    store = api.app.state.store
    engine = BJ.gateway(store.settings, store, types.SimpleNamespace(configured=False))
    with pytest.raises(J.JudgeError) as refused:
        engine({"subject": "hi"}, QUESTIONS)
    assert refused.value.code == "unconfigured"


def test_a_key_is_one_line_and_the_first_save_needs_one(api):
    for key in ("two\nlines", ""):
        body = {"key": key, "url": "", "expected_revision": 0}
        assert put(api, "providers/gateway", body, expected=422)["error"]["code"] == "key"


def test_a_fallback_says_agent_tools_did_not_answer():
    assert "Agent Tools" in fallback_words("unknown", "direct")


@pytest.mark.parametrize("answer, error", [({}, RuntimeError), ({"success": False}, None)])
def test_a_social_reply_without_a_receipt_is_never_called_sent(api, monkeypatch, answer, error):
    from backend.outbound_actions import Refused

    monkeypatch.setattr("backend.outbound_actions.vault", lambda: None)
    monkeypatch.setattr(outbound_social.connection, "target", lambda c, vault, settings: ("key", URL, {}))
    monkeypatch.setattr(outbound_social, "_reply", lambda operation, payload: ("replies", {}, ""))
    monkeypatch.setattr(outbound_social.gateway, "social", lambda *args, **kwargs: answer)
    row = {
        "id": "a",
        "operation": next(iter(outbound_social.REPLY_PATHS)),
        "payload": json.dumps({}),
        "destination": "",
    }
    with pytest.raises(error or Refused):
        outbound_social.dispatch(api.app.state.store, row)
