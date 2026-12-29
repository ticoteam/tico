"""The wizard's decisions key: a provider's key alone turns nothing on, so the .env also names the provider in the words
backend/decide_own.py reads."""

from types import SimpleNamespace

import pytest

from backend import decide_own
from setup import contract, dns, envfile, state
from setup.settings import Settings, from_saved
from setup.tests import fakes
from setup.tests.fakes import FakeShell
from setup.tests.helpers.wizard import BASE, go, secret_env  # noqa: F401  (secret_env: autouse)

DOMAIN = "tico.example.com"
PROVIDERS = [
    ("openai", "OPENAI_API_KEY", "openai"),
    ("anthropic", "ANTHROPIC_API_KEY", "anthropic"),
    ("gemini", "GEMINI_API_KEY", "google"),
]


def install(*args):
    """The .env a run sends to the server."""
    shell, d = FakeShell(), fakes.deps(records={(DOMAIN, dns.A): ["203.0.113.7"]})
    d.ssh_shell = lambda *a: shell
    argv = ["--target", "ssh", "--ssh", "root@h", "--server-ip", "203.0.113.7", "--yes", *BASE, *args]
    code, out = go(argv, deps=d)
    assert code == 0, out
    return envfile.parse(next(i for c, i in shell.calls if i and b"TICO_DOMAIN" in i).decode())


@pytest.mark.parametrize("provider, key, named", PROVIDERS)
def test_a_decisions_key_turns_decide_on_and_a_rerun_keeps_it(monkeypatch, provider, key, named):
    monkeypatch.setenv(key, "sk-private-0123456789")
    first = install("--decisions-provider", provider)
    assert (first["TICO_DECIDE_PROVIDER"], first[key]) == (named, "sk-private-0123456789")
    # What the server makes of that .env.
    chosen = decide_own.named(
        SimpleNamespace(
            decide_provider=first["TICO_DECIDE_PROVIDER"], decide_model="", decide_base_url="", decide_api_key=""
        )
    )
    assert (chosen.provider, chosen.key, chosen.why) == (named, "sk-private-0123456789", "")
    monkeypatch.delenv(key)
    assert install() == first


def test_no_provider_leaves_decide_unset_even_with_a_key_in_the_environment(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-for-something-else")
    assert not {"TICO_DECIDE_PROVIDER", *contract.DECISIONS_KEYS.values()} & set(install())


def test_a_rerun_with_another_provider_never_sends_it_the_last_ones_key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-private-0123456789")
    install("--decisions-provider", "gemini")
    monkeypatch.delenv("GEMINI_API_KEY")
    code, out = go(["--dry-run", "--target", "ssh", "--ssh", "root@h", *BASE, "--decisions-provider", "openai"])
    assert code == 0 and "TICO_DECIDE_PROVIDER=openai" in out
    argv = ["--target", "ssh", "--ssh", "root@h", "--yes", *BASE, "--decisions-provider", "openai"]
    code, out = go(argv)
    assert code == 2 and "OPENAI_API_KEY" in out
    assert "OPENAI_API_KEY" not in state.load(DOMAIN)[1]
    monkeypatch.setenv("OPENAI_API_KEY", "openai-private-0123456789")
    env = install("--decisions-provider", "openai")
    assert (env["TICO_DECIDE_PROVIDER"], env["OPENAI_API_KEY"]) == ("openai", "openai-private-0123456789")
    assert "GEMINI_API_KEY" not in env


def test_an_env_from_before_setup_named_the_provider_gets_it_on_the_next_run():
    restored = from_saved({"domain": DOMAIN}, "GEMINI_API_KEY=k-0123456789\n")
    assert restored.decisions_provider == "gemini" and restored.to_env()["TICO_DECIDE_PROVIDER"] == "google"


def test_the_named_provider_is_the_one_restored_when_the_env_holds_two_keys():
    env = "TICO_DECIDE_PROVIDER=openai\nOPENAI_API_KEY=k-openai\nGEMINI_API_KEY=k-gemini\n"
    restored = from_saved({"domain": DOMAIN}, env)
    assert (restored.decisions_provider, restored.decisions_key) == ("openai", "k-openai")


def test_a_provider_without_a_key_writes_nothing():
    assert "TICO_DECIDE_PROVIDER" not in Settings(domain=DOMAIN, decisions_provider="openai").to_env()
