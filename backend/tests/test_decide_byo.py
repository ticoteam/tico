"""Decide on the team's own model (clients/judge.py `llm_decide`, backend/decide_own.py): what each provider is sent,
what an answer must look like, which source answers, and that the spend cap and the audit hold for it."""

import io
import json
import urllib.error

import pytest

from backend import decide_own
from backend import judge as B
from backend.tests.helpers.api import headers
from backend.tests.helpers.judge import events
from clients import judge as J

QUESTIONS = {
    "bucket": {
        "type": "choice",
        "instructions": "Where does it go?",
        "criteria": {"archive": "noise", "reply": "answer it"},
    },
    "urgency": {"type": "score", "instructions": "How urgent?", "criteria": ["none", "soon", "now"]},
    "is_ask": {"type": "noul", "instructions": "Is someone asking for something?"},
}
ANSWERS = {
    "bucket": {"choice": "reply", "confidence": 0.8, "probabilities": {"archive": 0.2, "reply": 0.8}},
    "urgency": {"score": 1.5, "confidence": 0.7, "probabilities": {"0": 0.1, "1": 0.2, "2": 0.7}},
    "is_ask": {"noul": 0.9},
}
LOCAL = "http://127.0.0.1:11434/v1/chat/completions"
CHOICE = {"bucket": QUESTIONS["bucket"]}


def body_of(url, text):
    """`text` as the provider at `url` answers it, with about a thousand tokens in and a hundred out."""
    if "anthropic.com" in url:
        return {"content": [{"type": "text", "text": text}], "usage": {"input_tokens": 1000, "output_tokens": 100}}
    if "googleapis.com" in url:
        usage = {"promptTokenCount": 1000, "candidatesTokenCount": 60, "thoughtsTokenCount": 40}
        return {"candidates": [{"content": {"parts": [{"text": text}]}}], "usageMetadata": usage}
    usage = {"prompt_tokens": 1000, "completion_tokens": 100}
    return {"choices": [{"message": {"content": text}}], "usage": usage}


class Net:
    """The network the decision transports see: each request kept, and one answer for every model."""

    def __init__(self):
        self.requests, self.text, self.fail, self.usage = [], json.dumps({"answers": ANSWERS}), None, {}

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        if self.fail:
            raise self.fail
        body = body_of(request.full_url, self.text)
        if self.usage:
            body["usage"].update(self.usage)
        return io.BytesIO(json.dumps(body).encode())

    def urls(self):
        return [r.full_url for r in self.requests]


@pytest.fixture
def net(monkeypatch):
    found = Net()
    monkeypatch.setattr(J, "gateway_open", found)
    monkeypatch.setattr(J, "urlopen", found)
    for name in J.LLM_KEYS.values():
        monkeypatch.delenv(name, raising=False)
    return found


@pytest.fixture
def server(api, net, monkeypatch):
    """`server(field=value, ...)`: the app with those Decide settings and no others, its engine built again."""
    settings = api.app.state.store.settings

    def setup(**values):
        for name, value in values.items():
            monkeypatch.setattr(settings, name, value)
        api.app.state.judge = B.primary_engine(settings, api.app.state.store, api.app.state.vault)
        return api

    return setup


def save_key(api, kind="anthropic_key", secret="sk-ant-synthetic-company", company=True):
    saved = api.post(
        "/api/v2/model-subscriptions",
        json={"kind": kind, "name": kind, "secret": secret, **({"owner_id": ""} if company else {})},
        headers=headers("ana-test"),
    )
    assert saved.status_code == 200, saved.text
    return saved.json()["id"]


def ask(api, questions=QUESTIONS):
    return api.post(
        "/api/v2/decisions",
        json={"state": {"subject": "Hello"}, "questions": questions, "label": "acme@1"},
        headers=headers("ben-test"),
    )


def decide_view(api):
    return api.get("/api/v2/providers", headers=headers("ben-test")).json()["decide"]


# ------------------------------------------------------------------------------------------------ the transport
@pytest.mark.parametrize(
    ("provider", "base_url", "url", "header", "name"),
    [
        ("anthropic", None, "https://api.anthropic.com/v1/messages", "X-api-key", "Anthropic"),
        ("openai", None, "https://api.openai.com/v1/chat/completions", "Authorization", "OpenAI"),
        (
            "google",
            None,
            "https://generativelanguage.googleapis.com/v1beta/models/m-1:generateContent",
            "X-goog-api-key",
            "Google",
        ),
        ("openrouter", None, "https://openrouter.ai/api/v1/chat/completions", "Authorization", "OpenRouter"),
        ("local", LOCAL, LOCAL, None, "Local endpoint"),
        ("local", "https://llm.acme.example/v1/", "https://llm.acme.example/v1/chat/completions", None, "Own endpoint"),
    ],
)
def test_every_question_type_is_asked_and_answered_on_each_provider(net, provider, base_url, url, header, name):
    net.text = "```json\n" + net.text + "\n```"
    engine = J.llm_decide(provider, "" if base_url else "k-synthetic", "m-1", base_url=base_url)
    result = engine({"subject": "Hello"}, QUESTIONS, "acme@1")

    (request,) = net.requests
    assert request.full_url == url
    assert ("k-synthetic" in (request.get_header(header) or "")) if header else not request.has_header("Authorization")
    sent = request.data.decode()
    assert "Where does it go?" in sent and "subject" in sent
    # Only OpenRouter is asked for its own cost of the call: another server may refuse a field it does not know.
    assert json.loads(sent).get("usage") == ({"include": True} if provider == "openrouter" else None)
    assert result["answers"]["bucket"] == ANSWERS["bucket"]
    assert result["answers"]["urgency"]["score"] == 1.5 and result["answers"]["urgency"]["probabilities"][2] == 0.7
    assert result["answers"]["is_ask"] == {"noul": 0.9}
    assert (result["provider"], result["model"], result["calibrated"]) == (name, "m-1", False)
    assert (result["usage"].get("cost_usd") == 0.0) is (name == "Local endpoint")


@pytest.mark.parametrize(
    "text",
    [
        "I would reply.",
        "",
        "[]",
        json.dumps({"bucket": ANSWERS["bucket"]}),  # no `answers` map
        json.dumps({"answers": {"bucket": {"choice": "delete", "confidence": 0.9}}}),
        json.dumps({"answers": {"bucket": {"choice": "reply", "confidence": 80}}}),
        json.dumps({"answers": {"bucket": {"choice": "reply"}}}),
        '{"answers": {"bucket": {"choice": "reply", "confidence": NaN}}}',
    ],
)
def test_an_answer_that_is_not_what_was_asked_is_refused_and_still_counted_as_paid(net, text):
    net.text = text
    with pytest.raises(J.JudgeError) as failed:
        J.llm_decide("anthropic", "k-synthetic", "claude-haiku-5-5")({}, CHOICE)
    assert failed.value.code == "unavailable"
    (paid,) = failed.value.paid
    assert paid["model"] == "claude-haiku-5-5" and paid["usage"]["input_tokens"] == 1000


def test_scores_and_nouls_out_of_range_are_refused(net):
    for qid, answer in (("urgency", {"score": 3, "confidence": 1}), ("is_ask", {"noul": -0.1})):
        net.text = json.dumps({"answers": {qid: answer}})
        with pytest.raises(J.JudgeError, match=qid):
            J.llm_decide("openai", "k-synthetic", "m-1")({}, {qid: QUESTIONS[qid]})


@pytest.mark.parametrize(("status", "code"), [(401, "auth"), (429, "unavailable"), (500, "unavailable"), (404, "http")])
def test_a_refusal_keeps_its_status_and_never_the_providers_text(net, status, code):
    net.fail = urllib.error.HTTPError("https://x.example", status, "no", {}, io.BytesIO(b"secret echo"))
    with pytest.raises(J.JudgeError) as failed:
        J.llm_decide("openai", "k-synthetic", "m-1")({}, CHOICE)
    assert (failed.value.code, failed.value.status) == (code, status) and "echo" not in str(failed.value)


@pytest.mark.parametrize(
    "url",
    [
        "ftp://127.0.0.1/v1",
        "file:///etc/passwd",
        "127.0.0.1:11434",
        "http://",
        "http://u:p@h/v1",
        "http://h/?k=1",
        # The key and the state in the clear over the internet.
        "http://llm.acme.example/v1",
        "http://8.8.8.8/v1",
        # A cloud's metadata service, however its address is written, and addresses that are no server.
        "http://169.254.169.254/v1",
        "https://169.254.169.254/v1",
        "https://169.254.169.254./v1",
        "http://2852039166/v1",
        "http://[::ffff:169.254.169.254]/v1",
        "http://[fe80::1]/v1",
        "http://0.0.0.0:11434/v1",
        "http://[::]:11434/v1",
        "http://224.0.0.1/v1",
    ],
)
def test_an_unsafe_base_url_is_refused_before_anything_is_sent(net, url):
    with pytest.raises(J.JudgeError) as failed:
        J.llm_decide("local", "", "m-1", base_url=url)
    assert failed.value.code == "unconfigured" and net.requests == []


def test_a_key_is_needed_without_a_base_url():
    with pytest.raises(J.JudgeError) as failed:
        J.llm_decide("openai", "", "m-1")
    assert failed.value.code == "unconfigured"


def test_only_a_server_on_the_teams_own_network_is_free():
    for url in (
        "http://127.0.0.1:11434/v1",
        "http://localhost:11434/v1",
        "http://ollama:11434",
        "http://10.0.0.4/v1",
        "http://172.16.0.4/v1",
        "http://192.168.1.4/v1",
        "http://100.64.0.4/v1",  # Tailscale
        "http://[::1]:1",
        "http://a.internal",
    ):
        assert J.is_local(url) and J.chat_url(url).endswith("/v1/chat/completions"), url
    for url in ("https://llm.acme.example/v1", "https://8.8.8.8/v1", "https://localhost.acme.example"):
        assert not J.is_local(url) and J.chat_url(url), url
    for url in ("", "http://169.254.169.254/v1", "http://0.0.0.0:11434/v1", "http://[fe80::1]", "http://224.0.0.1"):
        assert not J.is_local(url), url


# ------------------------------------------------------------------------------------------------ which one answers
def test_the_order_is_gateway_typesafe_environment_saved_key_then_off(server, net):
    api = server()
    save_key(api)
    named = {"decide_provider": "openai", "decide_model": "gpt-4o-mini", "decide_api_key": "k-env"}

    server(gateway_key="gk", gateway_url="https://hq.example/v1/gateway/decisions", typesafe_api_key="ts", **named)
    assert decide_view(api) == {"mode": "gateway", "label": "Tico Agent Tools"}
    net.fail = TimeoutError()
    assert ask(api).status_code == 503
    assert net.urls() == ["https://hq.example/v1/gateway/decisions", J.URL]  # a Jev that fails is never replaced

    server(gateway_key="")
    assert decide_view(api)["mode"] == "typesafe"

    net.fail = None
    server(typesafe_api_key="")
    assert decide_view(api) == {"mode": "byo_env", "label": "Own OpenAI key (gpt-4o-mini)"}
    assert ask(api).status_code == 200 and net.urls()[-1] == J.LLM_URLS["openai"]

    server(decide_provider="", decide_model="", decide_api_key="")
    assert decide_view(api) == {"mode": "byo_key", "label": "Own Anthropic key (claude-haiku-5-5)"}
    assert ask(api).status_code == 200 and net.urls()[-1] == J.LLM_URLS["anthropic"]
    assert net.requests[-1].get_header("X-api-key") == "sk-ant-synthetic-company"

    with api.app.state.store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET status='needs_reconnect'")
    sent = len(net.requests)
    view = decide_view(api)
    assert view["mode"] == "off" and "OpenRouter key in Settings > Providers" in view["label"]
    assert ask(api).json()["error"]["code"] == "judge_unconfigured" and len(net.requests) == sent


def test_a_persons_own_key_and_a_bare_provider_key_never_decide_for_the_server(server, net, monkeypatch):
    api = server()
    save_key(api, company=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "an-synthetic")
    server()
    assert decide_view(api)["mode"] == "off"
    assert ask(api).status_code == 503 and net.requests == []


def test_only_an_owner_or_admin_saves_a_company_key_and_only_an_api_key(server, net):
    api = server()

    def post(token, path="", **body):
        return api.post(f"/api/v2/model-subscriptions{path}", json=body, headers=headers(token))

    key = {"kind": "openai_key", "secret": "sk-synthetic-openai", "owner_id": ""}
    refused = post("cara-test", **key)
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "forbidden"
    plan = post("ana-test", kind="claude_token", secret="sk-ant-oat01-" + "a" * 90, owner_id="")
    assert plan.status_code == 422 and plan.json()["error"]["code"] == "owner"
    mine = post("cara-test", kind="openai_key", secret="sk-synthetic-cara").json()
    assert mine["owner_id"] == "human:cara" and decide_view(api)["mode"] == "off"

    saved = post("ben-test", **key).json()  # an admin
    assert (saved["owner_id"], saved["owner_name"], saved["added_by"]) == ("", "", "human:ben")
    assert ask(api).status_code == 200 and net.requests[-1].get_header("Authorization") == "Bearer sk-synthetic-openai"

    sid = "/" + saved["id"]
    assert post("cara-test", sid, name="Mine").status_code == 403
    assert post("ana-test", sid, owner_id="", name="Team").json()["name"] == "Team"
    assert post("ana-test", sid, owner_id="human:ana").json()["error"]["code"] == "owner"  # never made personal
    assert post("ana-test", "/" + mine["id"], owner_id="").json()["error"]["code"] == "owner"  # nor the team's


def test_a_saved_key_with_no_value_never_hides_a_working_one(server, net):
    api = server()
    broken = save_key(api)
    save_key(api, "openai_key", "sk-synthetic-openai")
    with api.app.state.store.transaction() as c:
        c.execute(
            "UPDATE credentials SET ciphertext=NULL WHERE id=(SELECT credential_id FROM model_subscriptions WHERE id=?)",
            (broken,),
        )
    assert decide_view(api) == {"mode": "byo_key", "label": "Own OpenAI key (gpt-6-luna)"}
    assert ask(api).status_code == 200 and net.urls() == [J.LLM_URLS["openai"]]


def test_the_anthropic_key_is_found_before_the_openai_one(server):
    api = server()
    save_key(api, "openai_key", "sk-synthetic-openai")
    assert decide_view(api)["label"] == "Own OpenAI key (gpt-6-luna)"
    save_key(api)
    assert decide_view(api)["label"] == "Own Anthropic key (claude-haiku-5-5)"


def save_openrouter(api, secret="sk-or-synthetic-company"):
    saved = api.post("/api/v2/providers/openrouter", json={"secret": secret}, headers=headers("ana-test"))
    assert saved.status_code == 200, saved.text


def test_the_companys_openrouter_key_decides_after_its_own_api_keys_and_stops_once_removed(server, net):
    api = server()
    save_openrouter(api)
    assert decide_view(api) == {"mode": "byo_key", "label": "Own OpenRouter key (deepseek/deepseek-v4.1-flash)"}
    assert ask(api).status_code == 200 and net.urls() == [J.LLM_URLS["openrouter"]]
    assert net.requests[-1].get_header("Authorization") == "Bearer sk-or-synthetic-company"
    with api.app.state.store.read() as c:
        assert decide_own.ready(api.app.state.store.settings, c)

    save_openrouter(api, "sk-or-synthetic-second")  # replaced: the next call has the new one
    assert ask(api).status_code == 200
    assert net.requests[-1].get_header("Authorization") == "Bearer sk-or-synthetic-second"

    save_key(api, "openai_key", "sk-synthetic-openai")
    assert decide_view(api)["label"] == "Own OpenAI key (gpt-6-luna)"
    with api.app.state.store.transaction() as c:
        c.execute("UPDATE model_subscriptions SET status='needs_reconnect'")
    assert decide_view(api)["label"].startswith("Own OpenRouter key")

    assert api.delete("/api/v2/providers/openrouter", headers=headers("ana-test")).status_code == 200
    sent = len(net.requests)
    assert decide_view(api)["mode"] == "off"
    assert ask(api).status_code == 503 and len(net.requests) == sent


@pytest.mark.parametrize("change", ["proxied", "another agent's"])
def test_an_openrouter_key_the_assistant_does_not_hold_itself_never_decides(server, net, change):
    api = server()
    save_openrouter(api)
    with api.app.state.store.transaction() as c:
        if change == "proxied":
            c.execute(
                "UPDATE tools SET delivery='proxy' WHERE id=(SELECT tool_id FROM credentials WHERE env='OPENROUTER_API_KEY')"
            )
        else:
            c.execute("UPDATE credential_grants SET subject='bot:other' WHERE subject='bot:assistant'")
    assert decide_view(api)["mode"] == "off"
    assert ask(api).status_code == 503 and net.requests == []


@pytest.mark.parametrize(
    ("values", "why"),
    [
        ({"decide_base_url": "ftp://h/v1", "decide_model": "m"}, "TICO_DECIDE_BASE_URL is not"),
        ({"decide_base_url": LOCAL}, "TICO_DECIDE_MODEL is not set"),
        ({"decide_provider": "local", "decide_model": "m"}, "TICO_DECIDE_BASE_URL is not set"),
        ({"decide_provider": "nobody", "decide_model": "m"}, "TICO_DECIDE_PROVIDER is not"),
        ({"decide_provider": "xai", "decide_api_key": "k"}, "TICO_DECIDE_MODEL is not set"),
        ({"decide_provider": "openai"}, "OPENAI_API_KEY"),
        ({"decide_model": "m"}, "set TICO_DECIDE_PROVIDER"),
    ],
)
def test_a_wrong_setting_turns_decide_off_rather_than_sending_text_to_the_saved_key(server, net, values, why):
    api = server()
    save_key(api)
    server(**values)
    view = decide_view(api)
    assert view["mode"] == "off" and why in view["label"]
    assert ask(api).status_code == 503 and net.requests == []


def test_a_named_provider_uses_its_usual_key_and_a_custom_server_never_gets_it(server, net, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "an-synthetic")
    api = server(decide_provider="anthropic")
    assert ask(api).status_code == 200 and net.requests[-1].get_header("X-api-key") == "an-synthetic"
    server(decide_base_url="https://llm.acme.example/v1", decide_model="m-1")
    assert ask(api).status_code == 200
    assert net.requests[-1].full_url.startswith("https://llm.acme.example/")
    assert "an-synthetic" not in str(net.requests[-1].header_items())
    assert decide_view(api)["label"] == "Own endpoint (m-1)"


def test_rehearsal_asks_no_one(server):
    api = server(decide_base_url=LOCAL, decide_model="m-1", rehearsal=True)
    assert api.app.state.judge is None and decide_view(api)["mode"] == "off"


def test_the_environment_names_the_model(monkeypatch, tmp_path):
    from backend.config import Settings

    for name, value in {
        "TICO_DB": str(tmp_path / "hub.db"),
        "TICO_REGISTRY_DIR": str(tmp_path),
        "TICO_DECIDE_PROVIDER": " openai ",
        "TICO_DECIDE_MODEL": "m-1",
        "TICO_DECIDE_BASE_URL": LOCAL,
        "TICO_DECIDE_API_KEY": "k-synthetic",
    }.items():
        monkeypatch.setenv(name, value)
    settings = Settings.from_env()
    assert (settings.decide_provider, settings.decide_model, settings.decide_base_url) == ("openai", "m-1", LOCAL)
    assert settings.decide_api_key == "k-synthetic" and "k-synthetic" not in repr(settings)
    monkeypatch.setenv("TICO_REHEARSAL", "1")
    assert Settings.from_env().decide_api_key == ""


# ------------------------------------------------------------------------------------------------ the meter and the audit
def test_a_call_is_audited_and_priced_and_the_cap_stops_the_next(server, net):
    api = server(decide_provider="openai", decide_model="gpt-4o", decide_api_key="k-env", decisions_monthly_usd=0.2)
    assert ask(api).status_code == 200
    ((label, detail),) = events(api, "human:ben")
    assert label == "acme@1" and (detail["provider"], detail["model"]) == ("OpenAI", "gpt-4o")
    assert detail["cost_usd"] == pytest.approx(0.0035)  # 1,000 in at $2.50 and 100 out at $10 a million
    assert detail["answers"]["bucket"]["value"] == "reply" and "Hello" not in json.dumps(detail)

    server(decisions_monthly_usd=0.004)  # below what the next call could cost
    result = ask(api)
    assert result.status_code == 429 and result.json()["error"]["code"] == "spend_cap"
    assert len(net.requests) == 1


def test_an_unusable_answer_is_audited_and_its_cost_counted(server, net):
    api = server(decide_provider="google", decide_api_key="k-env")
    net.text = "no"
    assert ask(api).json()["error"]["code"] == "judge_unavailable"
    ((_, detail),) = events(api, "human:ben")
    # 1,000 in at $0.30 and 100 out at $2.50 a million: Gemini's thinking tokens are output too.
    assert detail["error"] == "unavailable" and detail["cost_usd"] == pytest.approx(0.00055)
    with api.app.state.store.read() as c:
        assert B.spent_this_month(c) == pytest.approx(0.00055)


def test_openrouter_counts_its_own_cost_else_the_models_list_price(server, net):
    api = server(decide_provider="openrouter", decide_api_key="k-env")
    assert ask(api).status_code == 200
    net.usage = {"cost": 0.0123}
    assert ask(api).status_code == 200
    costs = sorted(detail["cost_usd"] for _, detail in events(api, "human:ben"))
    # deepseek/deepseek-v4.1-flash: 1,000 in at $0.30 and 100 out at $1.20 a million, then what OpenRouter said.
    assert costs == [pytest.approx(0.00042), pytest.approx(0.0123)]


@pytest.mark.parametrize("usage", [{}, {"cost": None}, {"cost_usd": None}, {"cost": "0.5"}])
def test_a_local_model_costs_nothing_and_holds_nothing_under_the_cap(server, net, usage):
    net.usage = usage
    api = server(decide_base_url=LOCAL, decide_model="llama3.3", decisions_monthly_usd=0.0001)
    assert decide_view(api) == {"mode": "byo_env", "label": "Local endpoint (llama3.3)"}
    assert [ask(api).status_code for _ in range(2)] == [200, 200]
    assert [detail["cost_usd"] for _, detail in events(api, "human:ben")] == [0.0, 0.0]


def test_an_inbox_reserves_and_asks_the_teams_own_model(server, net):
    from backend import inbox_cache

    api = server(decide_base_url=LOCAL, decide_model="llama3.3")
    store = api.app.state.store
    with store.read() as c:
        engine = inbox_cache.engine_for(store, c, "human:ben")
    assert engine({}, CHOICE)["provider"] == "Local endpoint" and len(net.requests) == 1
