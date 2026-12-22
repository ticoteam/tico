"""The wizard's privacy choices (--offline, --no-support and the opt-outs in the environment): saved in the server's .env,
where Compose reads them on every start."""

import pytest

from setup import cli, dns, envfile, state, support
from setup.remote import LocalShell
from setup.tests import fakes
from setup.tests.fakes import CaptureIO, FakeShell
from setup.tests.helpers.hosted import HOSTED, over_ssh
from setup.tests.helpers.hosted import env_sent as hosted_env, go as hosted_go
from setup.tests.helpers.wizard import BASE, go, secret_env  # noqa: F401  (secret_env: autouse)

DOMAIN = "tico.example.com"
OFFLINE = {"TICO_SUPPORT": "off", "TICO_TELEMETRY": "off", "TICO_UPDATE_CHECK": "off"}
KEYS = {*OFFLINE, "DO_NOT_TRACK"}


def install(*args, base=BASE, io=None):
    """The privacy lines of the .env a run sends to the server, and what it printed."""
    shell, d = FakeShell(), fakes.deps(records={(DOMAIN, dns.A): ["203.0.113.7"]})
    d.ssh_shell = lambda *a: shell
    argv = ["--target", "ssh", "--ssh", "root@h", "--server-ip", "203.0.113.7", "--yes", *base, *args]
    code, out = go(argv, deps=d, io=io)
    assert code == 0, out
    env = envfile.parse(next(i for c, i in shell.calls if i and b"TICO_DOMAIN" in i).decode())
    return {k: v for k, v in env.items() if k in KEYS}, out


def test_offline_is_written_and_a_rerun_keeps_it(monkeypatch):
    for key in OFFLINE:
        monkeypatch.setenv(key, "on")  # the flag wins over what this shell exports
    env, out = install("--offline")
    assert env == OFFLINE
    assert "Tico counts installs" not in out and "TICO_TELEMETRY=off" in out
    for key in OFFLINE:
        monkeypatch.delenv(key)
    assert install()[0] == OFFLINE
    # Turned on again by name, one at a time.
    monkeypatch.setenv("TICO_UPDATE_CHECK", "on")
    assert install()[0] == {"TICO_SUPPORT": "off", "TICO_TELEMETRY": "off"}


def test_by_default_nothing_is_written():
    assert install()[0] == {}


def test_no_support_without_a_preset_turns_support_off_on_the_server():
    assert install("--no-support")[0] == {"TICO_SUPPORT": "off"}
    assert install()[0] == {"TICO_SUPPORT": "off"}


@pytest.mark.parametrize(
    "given, written",
    [
        ({"TICO_TELEMETRY": "0"}, {"TICO_TELEMETRY": "off"}),
        ({"DO_NOT_TRACK": "yes"}, {"DO_NOT_TRACK": "1"}),
        ({"TICO_UPDATE_CHECK": "FALSE", "TICO_SUPPORT": "off"}, {"TICO_UPDATE_CHECK": "off", "TICO_SUPPORT": "off"}),
        ({"TICO_TELEMETRY": "on", "DO_NOT_TRACK": "0", "TICO_SUPPORT": "on"}, {}),
    ],
)
def test_an_opt_out_in_the_environment_is_saved(monkeypatch, given, written):
    for key, value in given.items():
        monkeypatch.setenv(key, value)
    assert install()[0] == written


def test_a_rerun_that_asks_for_the_domain_keeps_every_saved_opt_out(monkeypatch):
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    assert install("--offline")[0] == {**OFFLINE, "DO_NOT_TRACK": "1"}
    monkeypatch.delenv("DO_NOT_TRACK")

    class DomainAsked(CaptureIO):
        def ask(self, question, default="", secret=False):
            return DOMAIN if "domain" in question.lower() and "email" not in question.lower() else default

    i = BASE.index("--domain")
    base = [a for a in BASE[:i] + BASE[i + 2 :] if a != "--non-interactive"]
    env, _ = install("--skip-dns-wait", base=base, io=DomainAsked(interactive=True))
    assert env == {**OFFLINE, "DO_NOT_TRACK": "1"}


def test_offline_refuses_a_gateway_invite_before_anything_is_saved(monkeypatch):
    monkeypatch.setenv("TICO_GATEWAY_INVITE", "inv_SECRET-0123456789")
    code, out = go(["--target", "ssh", "--ssh", "root@h", "--yes", *BASE, "--offline"])
    assert code == 2 and "--offline cannot be combined" in out and "inv_SECRET" not in out
    assert not state.load(DOMAIN)[0]


def test_on_a_server_tico_hosts_the_operators_own_support_switch_is_not_the_companys(monkeypatch):
    monkeypatch.setenv("TICO_SUPPORT", "off")
    argv = ["--target", "ssh", "--ssh", "root@203.0.113.7", "--yes", "--hosted", "own", "--preset", "recommended"]
    shell = FakeShell()
    code, out = hosted_go([*argv, *HOSTED], deps=over_ssh(shell))
    assert code == 0 and hosted_env(shell)["TICO_SUPPORT"] == "on", out
    shell = FakeShell()
    code, out = hosted_go([*argv, *HOSTED, "--offline"], deps=over_ssh(shell))
    assert code == 0 and OFFLINE.items() <= hosted_env(shell).items(), out


def test_offline_never_offers_to_send_an_error():
    assert support.off(cli.parser().parse_args(["--offline"])) and not support.off(cli.parser().parse_args([]))


def test_compose_on_this_server_reads_the_saved_switches_and_not_the_shells(monkeypatch):
    monkeypatch.setenv("TICO_TELEMETRY", "on")
    monkeypatch.setenv("TICO_HQ_URL", "https://hq.acme.example")
    res = LocalShell().run('echo "${TICO_TELEMETRY-unset} $TICO_HQ_URL"')
    assert res.stdout.split() == ["unset", "https://hq.acme.example"]
