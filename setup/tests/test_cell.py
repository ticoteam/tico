"""`python3 -m setup cell`: the multi-company host, run with a fake System (no Docker, no network, no root)."""

import fcntl
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from setup import cell, envfile
from setup.cell import Result

INVITE = "inv_" + "i" * 30
BACKUP_KEY, BACKUP_SECRET = "AKIA" + "B" * 16, "bk/" + "x" * 37
TOKEN = "eyJ" + "t" * 80


# --- arguments and the contract ----------------------------------------------------------------------------------


def test_argument_errors_answer_in_json(host):
    assert host("add", "--company", "boatyard") == {
        "ok": False,
        "error": "bad_args",
        "detail": "the following arguments are required: --domain, --owner-email, --auth, --issuer, --client-id, "
        "--client-secret-file",
    }
    assert host("frobnicate")["error"] == "bad_args"
    assert host()["error"] == "bad_args"
    assert host("status", "--company", "boatyard", "--bogus")["error"] == "bad_args"


def test_add_before_init_is_refused(host):
    assert host(*add_args(host))["error"] == "not_initialized"


@pytest.mark.parametrize("slug", ["Boatyard", "-boat", "boat-", "boat--yard", "boat_yard", "b" * 41, "", "boat.yard"])
def test_bad_slugs_are_refused(ready, slug):
    assert ready(add_args(ready)[0], f"--company={slug}", *add_args(ready)[3:])["error"] == "bad_slug"
    assert ready("status", f"--company={slug}")["error"] == "bad_slug"


@pytest.mark.parametrize("slug", sorted(cell.RESERVED))
def test_reserved_names_are_never_given_to_a_company(ready, slug):
    answer = ready(*add_args(ready, slug))
    assert answer["error"] == "reserved_name" and slug in answer["detail"]
    assert not (ready.root / "companies" / slug).exists()


def test_domain_must_be_the_slug_under_the_cell_domain(ready):
    args = add_args(ready)
    args[args.index("--domain") + 1] = "boatyard.example.com"
    assert ready(*args)["error"] == "bad_domain"


@pytest.mark.parametrize(
    "flag,value,error",
    [
        ("--owner-email", "not-an-email", "bad_args"),
        ("--owner-email", "a$b@c.de", "bad_args"),
        ("--issuer", "http://accounts.tico.team", "bad_args"),
        ("--client-id", "bad id", "bad_args"),
        ("--version", "latest", "bad_args"),
        ("--version", "v0.6.449", "bad_args"),  # below the v0.6.450 floor
        ("--version", "v0.6.450-rc.1", "bad_args"),  # a prerelease counts below its release
        ("--auth", "google", "bad_args"),
    ],
)
def test_add_checks_every_value_before_it_changes_anything(ready, flag, value, error):
    args = add_args(ready)
    args[args.index(flag) + 1] = value
    assert ready(*args)["error"] == error
    assert not (ready.root / "companies" / "boatyard").exists()


@pytest.mark.parametrize(
    "memory,ok",
    [
        ("2g", True),
        ("1536m", True),
        ("512m", True),
        ("16g", True),
        ("256m", False),
        ("17g", False),
        ("2gb", False),
        ("two", False),
    ],
)
def test_memory_limits(memory, ok):
    if ok:
        assert cell.check_memory(memory) == memory
    else:
        with pytest.raises(cell.CellError):
            cell.check_memory(memory)


def test_backup_options_go_together(ready):
    assert ready(*add_args(ready, "boatyard", "--backup-url", "s3://bucket/boatyard"))["error"] == "bad_args"


# --- secrets ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604])
def test_secret_files_others_can_read_are_refused(ready, mode):
    args = add_args(ready)
    args[args.index("--client-secret-file") + 1] = secret_file(ready.tmp, "loose", SECRET, mode)
    answer = ready(*args)
    assert answer["error"] == "secret_file" and "--client-secret-file" in answer["detail"]
    assert SECRET not in json.dumps(answer)


def test_missing_or_empty_secret_files(ready):
    args = add_args(ready)
    args[args.index("--client-secret-file") + 1] = str(ready.tmp / "nope")
    assert ready(*args)["error"] == "secret_file"
    args[args.index("--client-secret-file") + 1] = secret_file(ready.tmp, "empty", "")
    assert ready(*args)["error"] == "secret_file"


def test_secrets_never_reach_argv_or_stdout_and_live_only_in_0600_files(tmp_path):
    system = FakeSystem()
    root = tmp_path / "cell"
    out = io.StringIO()

    def call(*argv):
        cell.main(
            list(argv),
            system=system,
            root=root,
            host_root=tmp_path / "host",
            compose_source=ROOT / "compose.yaml",
            out=out,
        )

    call("init", "--tunnel-token-file", secret_file(tmp_path, "token", TOKEN), "--json")
    host_args = [
        "add",
        "--company",
        "boatyard",
        "--domain",
        "boatyard.tico.team",
        "--owner-email",
        "o@boatyard.example",
        "--auth",
        "oidc",
        "--issuer",
        "https://accounts.tico.team",
        "--client-id",
        "tc_1",
        "--client-secret-file",
        secret_file(tmp_path, "cs", SECRET),
        "--gateway-invite-file",
        secret_file(tmp_path, "invite", INVITE),
        "--backup-url",
        "s3://tico-hosting-backups/boatyard",
        "--backup-region",
        "us-west-2",
        "--backup-credentials-file",
        secret_file(
            tmp_path, "keys", json.dumps({"AccessKey": {"AccessKeyId": BACKUP_KEY, "SecretAccessKey": BACKUP_SECRET}})
        ),
        "--kms-key",
        KMS_ARN,
        "--kms-credentials-file",
        secret_file(
            tmp_path, "kms", json.dumps({"AccessKey": {"AccessKeyId": KMS_KEY_ID, "SecretAccessKey": KMS_SECRET}})
        ),
        "--version",
        "v1.2.3",
        "--json",
    ]
    call(*host_args)
    call(*host_args)
    call("status", "--company", "boatyard")
    call("update", "--company", "boatyard", "--version", "v1.2.4")
    system.health["boatyard.tico.team"] = 503  # an error path that prints log lines
    system.fail["logs"] = Result(0, f"server: TICO_OIDC_CLIENT_SECRET={SECRET} leaked by a bad log line\n")
    call("update", "--company", "boatyard", "--version", "v1.2.5", "--timeout", "1")
    printed, argv = out.getvalue(), system.argv_text()
    # Both releases stay unhealthy here, so the rollback says so too: two error paths with log lines.
    assert "rollback_failed" in printed and "did not come up" in printed and "********" in printed
    for secret in (SECRET, INVITE, BACKUP_SECRET, TOKEN, KMS_SECRET):
        assert secret not in printed and secret not in argv
    env = root / "companies" / "boatyard" / ".env"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    values = envfile.parse(env.read_text())
    assert values["TICO_OIDC_CLIENT_SECRET"] == SECRET and values["TICO_GATEWAY_INVITE"] == INVITE
    assert values["LITESTREAM_ACCESS_KEY_ID"] == BACKUP_KEY and values["LITESTREAM_SECRET_ACCESS_KEY"] == BACKUP_SECRET
    assert values["TICO_CREDENTIAL_KMS_ACCESS_KEY_ID"] == KMS_KEY_ID
    assert values["TICO_CREDENTIAL_KMS_SECRET_ACCESS_KEY"] == KMS_SECRET
    assert stat.S_IMODE((root / "tunnel.env").stat().st_mode) == 0o600
    assert (root / "tunnel.env").read_text() == f"TUNNEL_TOKEN={TOKEN}\n"
    link = root / "companies" / "boatyard" / "owner-link.txt"
    assert stat.S_IMODE(link.stat().st_mode) == 0o600 and link.read_text() not in printed


def test_an_unexpected_failure_is_still_one_scrubbed_json_answer(ready):
    def boom(*a, **k):
        raise RuntimeError(f"surprise with {SECRET} inside")

    ready.system.port_free = boom
    answer = ready(*add_args(ready))
    assert answer["ok"] is False and answer["error"] == "internal" and set(answer) == {"ok", "error", "detail"}
    assert SECRET not in answer["detail"] and "********" in answer["detail"]


@pytest.mark.parametrize(
    "text",
    [
        f"LITESTREAM_ACCESS_KEY_ID={BACKUP_KEY}\nLITESTREAM_SECRET_ACCESS_KEY={BACKUP_SECRET}",
        f"AWS_ACCESS_KEY_ID={BACKUP_KEY}\nAWS_SECRET_ACCESS_KEY={BACKUP_SECRET}",
        json.dumps({"AccessKey": {"AccessKeyId": BACKUP_KEY, "SecretAccessKey": BACKUP_SECRET}}),
        json.dumps({"AccessKeyId": BACKUP_KEY, "SecretAccessKey": BACKUP_SECRET}),
    ],
)
def test_backup_credential_formats(text):
    assert cell.backup_keys(text) == (BACKUP_KEY, BACKUP_SECRET)


def test_backup_credentials_without_keys_are_refused():
    with pytest.raises(cell.CellError) as e:
        cell.backup_keys("nothing=here")
    assert e.value.code == "secret_file"


# --- add, and adding again ---------------------------------------------------------------------------------------


def test_add_makes_the_hosted_server_and_answers_once_healthy(ready):
    answer = ready(*add_args(ready))
    assert answer == {
        "ok": True,
        "company": "boatyard",
        "url": "https://boatyard.tico.team",
        "port": 20000,
        "ready_ms": answer["ready_ms"],
        "version": "v1.2.3",
        "changed": True,
        "owner_link_file": str(ready.root / "companies" / "boatyard" / "owner-link.txt"),
        "kms": True,
        "kms_key": KMS_ARN,
    }
    assert isinstance(answer["ready_ms"], int)
    d = ready.root / "companies" / "boatyard"
    assert (d / "compose.yaml").read_text() == (ROOT / "compose.yaml").read_text()
    env = envfile.parse((d / ".env").read_text())
    assert env["TICO_DOMAIN"] == "boatyard.tico.team" and env["TICO_PORT"] == "20000"
    assert env["COMPOSE_PROJECT_NAME"] == "tico-boatyard" and env["TICO_TAG"] == "v1.2.3"
    assert env["TICO_HOSTED"] == "invited" and env["TICO_AUTH_PROXY"] == "oidc"
    assert env["TICO_OIDC_ISSUER"] == "https://accounts.tico.team" and env["TICO_OIDC_LABEL"] == "Tico account"
    assert env["TICO_INSTALL_PRESET"] == "recommended" and len(env["TICO_OWNER_LINK_HASH"]) == 64
    assert env["TICO_TRUSTED_PROXIES"] == "127.0.0.1/32,::1/128,10.208.0.1/32,10.224.0.1/32"
    assert env["TICO_CLIENT_IP_HEADER"] == "cf-connecting-ip" and env["TICO_EDGE_SUBNET"] == "10.224.0.0/28"
    assert env["TICO_TEAM_NAME"] == "Boatyard" and not [k for k in env if k.startswith("TICO_COMPANY_FILE")]
    # No front door, updater sidecar or profile of its own: the cell's router and tunnel are the front door.
    for key in ("COMPOSE_PROFILES", "CLOUDFLARE_TUNNEL_TOKEN"):
        assert key not in env
    # Its updater is the cell's, on its own network's gateway; TICO_UPDATES=tico would turn Update now and the update
    # keys off (backend/releases.py managed()), and TICO_CELL keeps its cloud-access cadence (backend/cloud_access.py).
    assert env["TICO_UPDATER_URL"] == "http://10.208.0.1:8090" and env["TICO_CELL"] == "1"
    assert "TICO_UPDATES" not in env
    override = (d / "compose.cell.yaml").read_text()
    assert "    environment:\n      TICO_CELL:\n" in override  # passed to the server from .env
    assert f"{d / 'control'}:/control" in override  # where it reads the token its updater checks
    assert "mem_limit: 2g" in override and "memswap_limit: 2g" in override and f"{d / 'data'}:/data" in override
    assert "subnet: 10.208.0.0/24" in override and f"{cell.LABEL}: boatyard" in override
    assert (str(d / "data"), 10001, 10001) in ready.system.chowns
    calls = ready.system.argv_text()
    assert "--project-name tico-boatyard" in calls and "up -d" in calls
    assert f"docker pull --quiet {cell.SERVER_IMAGE}:v1.2.3" in calls
    assert "caddy reload" in calls
    assert (
        "http://boatyard.tico.team:8080, http://boatyard-visuals.tico.team:8080 {\n\treverse_proxy 127.0.0.1:20000"
        in (ready.root / "router" / "Caddyfile").read_text()
    )


def test_adding_again_with_the_same_settings_changes_nothing(ready):
    first = ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    files = {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}
    calls = len(ready.system.calls)
    second = ready(*add_args(ready))
    assert second["changed"] is False and {k: v for k, v in second.items() if k not in ("ready_ms", "changed")} == {
        k: v for k, v in first.items() if k not in ("ready_ms", "changed")
    }
    assert {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()} == files  # the owner link hash is kept
    again = " ".join(" ".join(c) for c in ready.system.calls[calls:])
    assert "pull" not in again and "caddy reload" not in again


def test_adding_again_keeps_what_was_saved_when_an_option_is_left_out(ready):
    ready(
        *add_args(ready, "boatyard", "--memory", "3g", "--gateway-invite-file", secret_file(ready.tmp, "inv", INVITE))
    )
    args = add_args(ready)
    del args[args.index("--version") : args.index("--version") + 2]
    answer = ready(*args)
    assert answer["changed"] is False and answer["version"] == "v1.2.3"
    d = ready.root / "companies" / "boatyard"
    assert "mem_limit: 3g" in (d / "compose.cell.yaml").read_text()
    assert envfile.parse((d / ".env").read_text())["TICO_GATEWAY_INVITE"] == INVITE


def test_adding_again_with_a_new_secret_converges(ready):
    ready(*add_args(ready))
    args = add_args(ready)
    args[args.index("--client-secret-file") + 1] = secret_file(ready.tmp, "rotated", "rotated-" + "r" * 30)
    assert ready(*args)["changed"] is True
    env = envfile.parse((ready.root / "companies" / "boatyard" / ".env").read_text())
    assert env["TICO_OIDC_CLIENT_SECRET"] == "rotated-" + "r" * 30


def test_add_waits_for_health_and_says_why_it_failed(ready):
    ready.system.health["boatyard.tico.team"] = 502
    ready.system.fail["logs"] = Result(0, "tico: error: set TICO_OWNER_EMAIL\n")
    answer = ready(*add_args(ready, "boatyard", "--timeout", "2"))
    assert answer["error"] == "unhealthy" and "set TICO_OWNER_EMAIL" in answer["detail"]
    # The company stays, so the same add resumes it once the cause is fixed.
    ready.system.health.clear()
    assert ready(*add_args(ready))["ok"]


def test_add_refuses_when_containers_could_reach_the_metadata_service(ready):
    ready.system.imds = False
    answer = ready(*add_args(ready))
    assert answer["error"] == "not_initialized" and "metadata" in answer["detail"]


def test_a_company_file_is_refused_before_anything_is_made(ready):
    # A team is set up in the app now; an older caller's file is refused rather than dropped without a word.
    path = ready.tmp / "tico.company.yaml"
    path.write_text("company:\n  name: Boatyard Marine\n")
    answer = ready(*add_args(ready, "boatyard", "--company-file", str(path)))
    assert answer["error"] == "bad_args", answer
    assert not (ready.root / "companies" / "boatyard").exists()


def test_a_brief_is_checked_then_staged_for_the_server_to_keep(ready):
    """--brief: refused whole before anything is made when it is not a valid brief; valid, it waits in the company's
    data folder (the server's, 0600) in its canonical text for the server's first start (backend/setup_brief_apply.py)."""
    brief = json.loads((Path(__file__).parents[2] / "backend" / "tests" / "fixtures" / "setup_brief.json").read_text())
    bad = ready.tmp / "bad-brief.json"
    bad.write_text(json.dumps({**brief, "extra": 1}))
    answer = ready(*add_args(ready, "boatyard", "--brief", str(bad)))
    assert answer["error"] == "bad_brief" and "extra" in answer["detail"], answer
    assert not (ready.root / "companies" / "boatyard").exists()
    good = ready.tmp / "brief.json"
    good.write_text(json.dumps({**brief, "goal": "  Double wholesale  "}))
    assert ready(*add_args(ready, "boatyard", "--brief", str(good)))["ok"]
    staged = ready.root / "companies" / "boatyard" / "data" / cell.BRIEF_NAME
    assert json.loads(staged.read_text())["goal"] == "Double wholesale"
    assert stat.S_IMODE(staged.stat().st_mode) == 0o600
    assert (str(staged), cell.SERVER_UID, cell.SERVER_UID) in ready.system.chowns


# --- ports and networks ---------------------------------------------------------------------------------------


def test_ports_never_collide_and_survive_restarts(ready):
    assert [ready(*add_args(ready, s))["port"] for s in ("alpha", "bravo", "charlie")] == [20000, 20001, 20002]
    assert ready("remove", "--company", "alpha")["removed"] is True
    ready.system.busy_ports.add(20000)  # something else on the host took it meanwhile
    assert ready(*add_args(ready, "delta"))["port"] == 20003
    ready.system.busy_ports.clear()
    assert ready(*add_args(ready, "echo"))["port"] == 20000
    # A new process (a host restart) reads the same ports back from disk.
    assert {c["company"]: c["port"] for c in ready("list")["companies"]} == {
        "bravo": 20001,
        "charlie": 20002,
        "delta": 20003,
        "echo": 20000,
    }


def test_remove_keep_data_keeps_the_port_for_a_later_add(ready):
    ready(*add_args(ready, "alpha"))
    ready(*add_args(ready, "bravo"))
    assert ready("remove", "--company", "alpha", "--keep-data") == {
        "ok": True,
        "company": "alpha",
        "removed": True,
        "kept_data": True,
    }
    assert (ready.root / "companies" / "alpha" / "data").is_dir()
    assert ready(*add_args(ready, "charlie"))["port"] == 20002
    assert ready(*add_args(ready, "alpha"))["port"] == 20000


def test_each_index_has_its_own_networks():
    seen = set()
    for i in (0, 1, 255, 256, cell.MAX_COMPANIES - 1):
        n = cell.networks(i)
        assert n["default_subnet"] not in seen and n["edge_subnet"] not in seen
        seen |= {n["default_subnet"], n["edge_subnet"]}
    import ipaddress

    last = cell.networks(cell.MAX_COMPANIES - 1)
    assert ipaddress.ip_network(last["default_subnet"]).subnet_of(cell.DEFAULT_NETS)
    assert ipaddress.ip_network(last["edge_subnet"]).subnet_of(cell.EDGE_NETS)


# --- the router ------------------------------------------------------------------------------------------------


def test_router_config_routes_each_host_and_refuses_the_rest():
    text = cell.router_config([{"domain": "b.tico.team", "port": 20001}, {"domain": "a.tico.team", "port": 20000}])
    assert text.index("http://a.tico.team:8080") < text.index("http://b.tico.team:8080")
    assert "reverse_proxy 127.0.0.1:20001" in text and "header_up X-Forwarded-Proto https" in text
    assert "default_bind 127.0.0.1" in text and "auto_https off" in text
    assert text.rstrip().endswith('respond "No Tico company at this address." 404\n}')


def test_router_drops_removed_companies(ready):
    ready(*add_args(ready, "alpha"))
    ready(*add_args(ready, "bravo"))
    ready("remove", "--company", "alpha", "--keep-data")
    text = (ready.root / "router" / "Caddyfile").read_text()
    assert "alpha.tico.team" not in text and "bravo.tico.team" in text


def test_a_config_the_router_refuses_is_put_back(ready):
    ready(*add_args(ready, "alpha"))
    before = (ready.root / "router" / "Caddyfile").read_text()
    ready.system.fail["caddy reload"] = Result(1, "", "Error: adapting config")
    answer = ready(*add_args(ready, "bravo"))
    assert answer["error"] == "router_failed"
    assert (ready.root / "router" / "Caddyfile").read_text() == before


def test_the_router_holds_requests_while_a_server_is_down():
    text = cell.router_config([{"slug": "a", "domain": "a.tico.team", "port": 20000}])
    site = text[text.index("http://a.tico.team:8080") : text.index("http://:8080")]
    assert "lb_try_duration 30s" in site and "lb_try_interval 250ms" in site and "stream_close_delay 5m" in site
    # what still fails is a plain 503 with Retry-After, never Caddy's 502
    assert "handle_errors {" in site and "header Retry-After 5" in site and f'respond "{cell.HOLD_BODY}" 503' in site
    assert "lb_retry_match" not in site  # a write that reached the server is never sent twice


def test_a_sleeping_company_goes_to_the_wake_service_and_a_stopped_one_is_a_503():
    text = cell.router_config(
        [
            {"slug": "a", "domain": "a.tico.team", "port": 20000, "state": "sleeping", "aliases": ["a.example.com"]},
            {"slug": "b", "domain": "b.tico.team", "port": 20001, "state": "stopped"},
        ]
    )
    a = text[text.index("http://a.tico.team:8080") : text.index("http://b.tico.team")]
    assert a.startswith("http://a.tico.team:8080, http://a.example.com:8080 {")
    assert "reverse_proxy 127.0.0.1:8082" in a and "header_up X-Tico-Cell-Wake a\n" in a and "20000" not in a
    assert "lb_try_duration 30s" in a and "handle_errors" in a  # the hold covers the wake service's own restart
    b = text[text.index("http://b.tico.team") : text.index("http://:8080")]
    assert 'respond "This Tico company is stopped." 503' in b and "reverse_proxy" not in b


# --- init ------------------------------------------------------------------------------------------------------


def test_init_sets_up_the_host_once(host):
    daemon = host.etc / "etc/docker/daemon.json"
    daemon.parent.mkdir(parents=True)
    daemon.write_text(json.dumps({"log-opts": {"max-size": "50m"}, "data-root": "/var/lib/docker"}))
    first = host("init", "--tunnel-token-file", secret_file(host.tmp, "token", TOKEN), "--json")
    assert first["ok"] and first["tunnel"] is True and first["domain"] == "tico.team"
    merged = json.loads(daemon.read_text())
    assert merged["log-opts"] == {"max-size": "50m"} and merged["data-root"] == "/var/lib/docker"
    assert merged["live-restore"] is True
    script = (host.etc / cell.FIREWALL_SCRIPT).read_text()
    assert "169.254.169.254/32 -j REJECT" in script and "DOCKER-USER" in script
    assert "Before=docker.service" in (host.etc / cell.FIREWALL_UNIT).read_text()
    assert "ExecStartPost=/usr/local/sbin/tico-cell-firewall" in (host.etc / cell.DOCKER_DROPIN).read_text()
    edge = (host.root / "edge.yaml").read_text()
    assert "network_mode: host" in edge and "tunnel:" in edge and f"{host.root}/tunnel.env" in edge
    assert '"*.tico.team"' in (host.root / "tunnel" / "cloudflared.yml").read_text()
    calls = host.system.argv_text()
    assert "systemctl restart docker" in calls and "systemctl enable tico-cell-firewall.service" in calls
    assert "systemctl restart --no-block tico-cell-updater.service" in calls and "updater" in first["changed"]
    n = len(host.system.calls)
    second = host("init", "--json")
    assert second["ok"] and second["changed"] == [] and second["tunnel"] is True
    # Only a look at whether the updater runs: nothing restarts or is reinstalled.
    assert [c for c in host.system.calls[n:] if c[0] == "systemctl"] == [
        ["systemctl", "is-active", "--quiet", "tico-cell-updater.service"],
        ["systemctl", "is-active", "--quiet", "tico-cell-wake.service"],
    ]


def test_init_without_a_token_runs_only_the_router(host):
    answer = host("init", "--domain", "cell.example.com", "--json")
    assert answer["tunnel"] is False and "tunnel:" not in (host.root / "edge.yaml").read_text()
    assert json.loads((host.root / "cell.json").read_text())["domain"] == "cell.example.com"


def test_the_router_keeps_net_bind_service_so_caddy_can_exec(host):
    router = cell.edge_compose(host.root, tunnel=True).split("  tunnel:")[0]
    assert "cap_add: [NET_BIND_SERVICE]" in router and "cap_drop: [ALL]" in router
    assert "no-new-privileges:true" in router and "read_only: true" in router


def test_init_gives_the_tunnel_directory_to_cloudflared(host):
    host("init", "--tunnel-token-file", secret_file(host.tmp, "token", TOKEN), "--json")
    d = host.root / "tunnel"
    assert (str(d), 65532, 65532) in host.system.chowns
    assert (str(d / "cloudflared.yml"), 65532, 65532) in host.system.chowns
    assert stat.S_IMODE(d.stat().st_mode) == 0o700


def test_rerunning_init_sets_the_tunnel_owner_again(host):
    token = secret_file(host.tmp, "token", TOKEN)
    host("init", "--tunnel-token-file", token, "--json")
    host.system.chowns.clear()
    answer = host("init", "--json")
    assert answer["ok"] and answer["changed"] == []
    assert (str(host.root / "tunnel"), 65532, 65532) in host.system.chowns


def test_init_installs_docker_when_missing(host):
    host.system.fail["compose version"] = Result(1, "", "docker: not found")
    host("init", "--json")
    assert any(c[:2] == ["sh", "-c"] and "get.docker.com" in c[2] for c in host.system.calls)


def test_init_stops_when_the_metadata_block_is_not_in_place(host):
    host.system.imds = False
    assert host("init", "--json")["error"] == "firewall_failed"


def test_init_cannot_move_a_cell_with_companies(ready):
    ready(*add_args(ready))
    assert ready("init", "--domain", "other.example.com", "--json")["error"] == "bad_domain"


# --- the other commands ----------------------------------------------------------------------------------------


def test_list_status_stop_start(ready):
    assert ready("list") == {"ok": True, "companies": []}
    ready(*add_args(ready))
    status = ready("status", "--company", "boatyard", "--json")
    assert status["state"] == "running" and status["healthy"] is True and status["port"] == 20000
    assert ready("stop", "--company", "boatyard") == {
        "ok": True,
        "company": "boatyard",
        "state": "stopped",
        "changed": True,
    }
    assert ready("stop", "--company", "boatyard")["changed"] is False
    assert ready("status", "--company", "boatyard")["state"] == "stopped"
    assert ready("list")["companies"][0]["state"] == "stopped"
    started = ready("start", "--company", "boatyard")
    assert started["ok"] and started["changed"] is True and started["port"] == 20000
    assert ready("status", "--company", "nobody")["error"] == "not_found"


def test_update_refuses_a_release_below_v0_6_0_before_it_changes_anything(ready):
    ready(*add_args(ready))
    env = (ready.root / "companies" / "boatyard" / ".env").read_text()
    for version in ("v0.6.449", "v0.6.450-rc.1"):
        answer = ready("update", "--company", "boatyard", "--version", version)
        assert answer["error"] == "bad_args" and "older than v0.6.450" in answer["detail"]
    assert (ready.root / "companies" / "boatyard" / ".env").read_text() == env
    assert ready("update", "--company", "boatyard", "--version", "v1.3.0-rc.1")["ok"]  # a prerelease above it is fine


def test_update_snapshots_then_runs_the_new_release(ready):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    answer = ready("update", "--company", "boatyard", "--version", "v1.3.0", "--json")
    assert answer["ok"] and answer["version"] == "v1.3.0" and answer["changed"] is True
    assert envfile.parse((d / ".env").read_text())["TICO_TAG"] == "v1.3.0"
    assert [p.name.endswith("-v1.2.3") for p in (d / "snapshots").iterdir()] == [True]
    assert ready("update", "--company", "boatyard", "--version", "v1.3.0")["changed"] is False
    # A later add without --version keeps the updated release.
    args = add_args(ready)
    del args[args.index("--version") : args.index("--version") + 2]
    assert ready(*args) | {"ready_ms": 0} == answer | {"ready_ms": 0, "changed": False}


def test_a_failed_update_puts_the_old_release_and_database_back(ready):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    ready.system.health["boatyard.tico.team"] = 503

    real_run = ready.system.run

    def migrating(argv, **kw):  # the new release migrates the database, then never gets healthy
        if "up" in argv and "--project-name" in argv:
            env = envfile.parse((d / ".env").read_text())
            if env["TICO_TAG"] == "v2.0.0":
                (d / "data" / "hub.sqlite").write_text("db v2")
            else:
                ready.system.health.clear()
        return real_run(argv, **kw)

    ready.system.run = migrating
    answer = ready("update", "--company", "boatyard", "--version", "v2.0.0", "--timeout", "1")
    assert answer["ok"] is False and answer["error"] == "update_failed" and answer["version"] == "v1.2.3"
    assert (d / "data" / "hub.sqlite").read_text() == "db v1"
    assert envfile.parse((d / ".env").read_text())["TICO_TAG"] == "v1.2.3"
    assert ready("status", "--company", "boatyard")["version"] == "v1.2.3"


def test_a_release_that_cannot_be_pulled_changes_nothing(ready):
    ready(*add_args(ready))
    env_before = (ready.root / "companies" / "boatyard" / ".env").read_text()
    ready.system.fail["pull --quiet"] = Result(1, "", "manifest unknown")
    answer = ready("update", "--company", "boatyard", "--version", "v9.0.0")
    assert answer["error"] == "pull_failed"
    assert (ready.root / "companies" / "boatyard" / ".env").read_text() == env_before
    assert "stop" not in ready.system.calls[-1]


def test_remove_cleans_up_and_is_idempotent(ready):
    ready(*add_args(ready))
    assert ready("remove", "--company", "boatyard", "--json") == {
        "ok": True,
        "company": "boatyard",
        "removed": True,
        "kept_data": False,
    }
    assert "down --remove-orphans --volumes" in ready.system.argv_text()
    assert not (ready.root / "companies" / "boatyard").exists()
    assert "boatyard" not in (ready.root / "router" / "Caddyfile").read_text()
    assert ready("remove", "--company", "boatyard") == {
        "ok": True,
        "company": "boatyard",
        "removed": False,
        "kept_data": False,
    }


def test_the_setup_cli_hands_cell_commands_over(monkeypatch):
    from setup import cli

    seen = []
    monkeypatch.setattr(cell, "main", lambda argv: seen.append(argv) or 0)
    assert cli.main(["cell", "list", "--json"]) == 0 and seen == [["list", "--json"]]


def test_updating_a_stopped_company_keeps_it_stopped(ready):
    ready(*add_args(ready))
    ready("stop", "--company", "boatyard")
    answer = ready("update", "--company", "boatyard", "--version", "v1.4.0")
    assert answer["ok"] and answer["version"] == "v1.4.0" and answer["ready_ms"] == 0
    assert ready("status", "--company", "boatyard")["state"] == "stopped"
    assert ready("start", "--company", "boatyard")["version"] == "v1.4.0"


def caddyfile(host):
    return (host.root / "router" / "Caddyfile").read_text()


def test_sleep_routes_to_the_wake_service_and_wake_routes_back(ready):
    ready(*add_args(ready))
    assert ready("sleep", "--company", "boatyard") == {
        "ok": True,
        "company": "boatyard",
        "state": "sleeping",
        "changed": True,
    }
    assert ready.system.ps["boatyard"][0] == "exited" and record(ready)["state"] == "sleeping"
    assert "reverse_proxy 127.0.0.1:8082" in caddyfile(ready) and "127.0.0.1:20000" not in caddyfile(ready)
    assert ready("sleep", "--company", "boatyard")["changed"] is False
    ready.system.probes.clear()
    status = ready("status", "--company", "boatyard")
    assert status["state"] == "sleeping" and status["healthy"] is False
    assert ready.system.probes == []  # a probe through the router would wake it
    assert ready("list")["companies"][0]["state"] == "sleeping"
    woke = ready("wake", "--company", "boatyard")
    assert woke["ok"] and woke["changed"] is True and record(ready)["state"] == "running"
    assert ready.system.probes == [("boatyard.tico.team", 20000)]  # on its own port: the route still led to wake
    assert "reverse_proxy 127.0.0.1:20000" in caddyfile(ready) and "8082" not in caddyfile(ready)
    ready.system.probes.clear()
    again = ready("wake", "--company", "boatyard")
    assert again["ok"] and again["changed"] is False and ready.system.probes == [("boatyard.tico.team", 8080)]


def test_stop_answers_503_and_start_routes_back(ready):
    ready(*add_args(ready))
    ready("stop", "--company", "boatyard")
    assert 'respond "This Tico company is stopped." 503' in caddyfile(ready)
    assert ready("wake", "--company", "boatyard")["error"] == "not_sleeping"  # staff stopped it: wake leaves it
    assert ready.system.ps["boatyard"][0] == "exited"
    ready("start", "--company", "boatyard")
    assert "reverse_proxy 127.0.0.1:20000" in caddyfile(ready)
    ready("sleep", "--company", "boatyard")
    assert ready("start", "--company", "boatyard")["ok"] and "8082" not in caddyfile(ready)


def test_a_wake_that_does_not_come_up_sleeps_again(ready):
    ready(*add_args(ready))
    ready("sleep", "--company", "boatyard")
    ready.system.health["boatyard.tico.team"] = 500
    answer = ready("wake", "--company", "boatyard", "--timeout", "2")
    assert answer["error"] == "unhealthy" and "on its port 20000" in answer["detail"]
    assert ready.system.ps["boatyard"][0] == "exited" and record(ready)["state"] == "sleeping"
    assert "reverse_proxy 127.0.0.1:8082" in caddyfile(ready)


def test_a_sleep_whose_stop_fails_keeps_the_company_as_it_was(ready):
    ready(*add_args(ready))
    ready.system.fail["stop server"] = Result(1, "", "cannot stop")
    assert ready("sleep", "--company", "boatyard")["error"] == "stop_failed"
    assert record(ready)["state"] == "running" and "reverse_proxy 127.0.0.1:20000" in caddyfile(ready)


def test_updating_a_sleeping_company_keeps_it_asleep_and_its_wake_is_guarded(ready):
    ready(*add_args(ready))
    ready("sleep", "--company", "boatyard")
    answer = ready("update", "--company", "boatyard", "--version", "v1.4.0")
    assert answer["ok"] and answer["ready_ms"] == 0 and record(ready)["pending"]["from"] == "v1.2.3"
    assert ready.system.ps["boatyard"][0] == "exited" and record(ready)["state"] == "sleeping"
    woke = ready("wake", "--company", "boatyard")
    assert woke["ok"] and woke["version"] == "v1.4.0" and "pending" not in record(ready)


def test_sleep_sets_a_timed_wake_and_a_sleep_without_one_clears_it(ready):
    ready(*add_args(ready))
    at = utc_in(2 * 86400)
    assert ready("sleep", "--company", "boatyard", "--wake-at", at)["changed"] is True
    assert record(ready)["state"] == "sleeping" and record(ready)["wake_at"] == at
    later = utc_in(3 * 86400)  # already asleep: the time changes, nothing is stopped again
    assert ready("sleep", "--company", "boatyard", "--wake-at", later)["changed"] is False
    assert record(ready)["wake_at"] == later and ready.system.ps["boatyard"][0] == "exited"
    assert ready("sleep", "--company", "boatyard")["changed"] is False
    assert "wake_at" not in record(ready) and record(ready)["state"] == "sleeping"


@pytest.mark.parametrize("how", ["wake", "start", "stop", "add"])
def test_a_timed_wake_is_cleared_by_any_path_that_starts_or_stops_the_company(ready, how):
    ready(*add_args(ready))
    ready("sleep", "--company", "boatyard", "--wake-at", utc_in(86400))
    assert record(ready)["wake_at"]
    if how == "add":
        assert ready(*add_args(ready))["ok"]
    else:
        assert ready(how, "--company", "boatyard")["ok"]
    assert "wake_at" not in record(ready)


@pytest.mark.parametrize(
    "value", ["2026-10-30 18:00:00Z", "tomorrow", "2026-10-30T18:00:00", "2026-10-30", "", "2099-01-01T00:00:00Z"]
)
def test_a_wake_at_that_is_not_utc_or_is_too_far_out_changes_nothing(ready, value):
    ready(*add_args(ready))
    answer = ready("sleep", "--company", "boatyard", "--wake-at", value)
    assert answer["ok"] is False and answer["error"] == "bad_wake_at"
    assert record(ready)["state"] == "running" and "wake_at" not in record(ready)


def test_wake_at_is_stored_in_utc_and_may_be_up_to_31_days_out():
    assert cell.wake_at_text(None) is None
    assert cell.wake_at_text("2026-10-30T20:00:00+02:00") == "2026-10-30T18:00:00Z"
    assert cell.wake_at_text("2026-10-30T18:00:00.250Z") == "2026-10-30T18:00:00Z"
    assert cell.wake_at_text("2026-10-30T18:00Z") == "2026-10-30T18:00:00Z"
    later = utc_in(30 * 86400)
    assert cell.wake_at_text(later) == later
    for bad in (
        "2026-10-30T18:00:00",
        "2026-10-30T18:00:00 Z",
        "2026-10-30 18:00:00Z",
        "2026-10-30t18:00:00z",
        "20261030T180000Z",
        "2026-10-30T18:00:00+0200",
        "2026-10-30",
        1761847200,
        ["2026-10-30T18:00:00Z"],
    ):
        with pytest.raises(cell.CellError) as e:
            cell.wake_at_text(bad)
        assert e.value.code == "bad_wake_at"


@pytest.mark.parametrize("value", ["", "abc", "-5", "1441", "99999", "1.5", "+30"])
def test_sleep_minutes_must_be_a_whole_number_from_0_to_1440(ready, value):
    before = ready(*add_args(ready))
    answer = ready(*add_args(ready, "boatyard", "--sleep-minutes", value))
    assert answer["ok"] is False and answer["error"] == "bad_args" and "--sleep-minutes" in answer["detail"]
    assert "sleep_minutes" not in record(ready) and before["ok"]
    assert ready("set-sleep", "--company", "boatyard", "--minutes", value)["error"] == "bad_args"
    assert "sleep_minutes" not in record(ready)


@pytest.mark.parametrize("value", [0, 30, 1440])
def test_add_stores_the_sleep_policy_and_set_sleep_changes_it(ready, value):
    assert ready(*add_args(ready, "boatyard", "--sleep-minutes", str(value)))["ok"]
    assert record(ready)["sleep_minutes"] == value
    assert ready("set-sleep", "--company", "boatyard", "--minutes", "45") == {
        "ok": True,
        "company": "boatyard",
        "sleep_minutes": 45,
        "changed": True,
    }
    assert record(ready)["sleep_minutes"] == 45
    assert ready("set-sleep", "--company", "boatyard", "--minutes", "45")["changed"] is False


def test_set_sleep_zero_is_never_and_default_removes_the_policy(ready):
    ready(*add_args(ready))
    assert "sleep_minutes" not in record(ready)  # no policy until staff set one
    assert ready("set-sleep", "--company", "boatyard", "--minutes", "default")["changed"] is False
    assert ready("set-sleep", "--company", "boatyard", "--minutes", "0") == {
        "ok": True,
        "company": "boatyard",
        "sleep_minutes": 0,
        "changed": True,
    }
    assert record(ready)["sleep_minutes"] == 0
    assert ready("set-sleep", "--company", "boatyard", "--minutes", "default") == {
        "ok": True,
        "company": "boatyard",
        "sleep_minutes": None,
        "changed": True,
    }
    assert "sleep_minutes" not in record(ready)


def test_set_sleep_refuses_an_unknown_or_removed_company_and_changes_nothing(ready):
    assert ready("set-sleep", "--company", "nobody", "--minutes", "30")["error"] == "not_found"
    ready(*add_args(ready))
    ready("remove", "--company", "boatyard", "--keep-data")
    assert ready("set-sleep", "--company", "boatyard", "--minutes", "30")["error"] == "not_found"
    assert record(ready)["state"] == "removed" and "sleep_minutes" not in record(ready)


def test_add_again_keeps_the_saved_sleep_policy_unless_the_flag_is_given(ready):
    ready(*add_args(ready, "boatyard", "--sleep-minutes", "30"))
    assert ready(*add_args(ready))["changed"] is False and record(ready)["sleep_minutes"] == 30
    ready("set-sleep", "--company", "boatyard", "--minutes", "90")
    assert ready(*add_args(ready))["ok"] and record(ready)["sleep_minutes"] == 90  # set by staff, kept
    assert ready(*add_args(ready, "boatyard", "--sleep-minutes", "0"))["ok"] and record(ready)["sleep_minutes"] == 0
    assert ready(*add_args(ready, "boatyard", "--sleep-minutes", "12", "--memory", "3g"))["ok"]
    assert record(ready)["sleep_minutes"] == 12 and record(ready)["memory"] == "3g"


def test_init_installs_the_wake_service(host):
    first = host("init", "--json")
    unit = (host.etc / cell.WAKE_UNIT).read_text()
    assert f"WorkingDirectory={ROOT}" in unit and f"-m setup.cell_wake --root {host.root}" in unit
    assert "wake" in first["changed"]
    assert ["systemctl", "restart", "--no-block", cell.WAKE_SERVICE] in host.system.calls


# --- review fixes: remove, the metadata block, updates and locks ---------------------------------------------------


def held(root, name):
    """Whether some command holds the lock `name` now (another open file's flock conflicts, in this process too)."""
    fd = os.open(root / "locks" / f"{name}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def test_remove_frees_the_slot_only_after_the_router_dropped_the_route(ready):
    ready(*add_args(ready, "alpha"))
    seen, real = [], ready.system.run

    def watch(argv, **kw):
        if "reload" in argv and "caddy" in argv:
            seen.append((held(ready.root, "cell"), (ready.root / "companies" / "alpha").exists()))
        return real(argv, **kw)

    ready.system.run = watch
    assert ready("remove", "--company", "alpha")["removed"] is True
    assert seen == [(True, True)]  # reloaded under the cell lock, while alpha still held its port


def test_a_router_that_refuses_the_removal_keeps_the_slot_taken(ready):
    ready(*add_args(ready, "alpha"))
    ready.system.fail["caddy reload"] = Result(1, "", "Error: adapting config")
    assert ready("remove", "--company", "alpha")["error"] == "router_failed"
    assert record(ready, "alpha")["state"] == "removed"
    ready.system.fail.clear()
    # alpha's route may still be live, so its port goes to no one else until the removal finishes.
    assert ready(*add_args(ready, "bravo"))["port"] == 20001
    assert ready("remove", "--company", "alpha")["removed"] is True
    assert not (ready.root / "companies" / "alpha").exists()
    assert "alpha" not in (ready.root / "router" / "Caddyfile").read_text()
    assert ready(*add_args(ready, "charlie"))["port"] == 20000


def test_the_metadata_block_must_be_the_first_rule(ready):
    ready.system.docker_user = ["-A DOCKER-USER -s 10.0.0.0/8 -j ACCEPT", cell.IMDS_LINE, "-A DOCKER-USER -j RETURN"]
    assert ready(*add_args(ready))["error"] == "not_initialized"
    assert ready("init", "--json")["error"] == "firewall_failed"
    ready.system.docker_user = [cell.IMDS_LINE, "-A DOCKER-USER -s 10.0.0.0/8 -j ACCEPT"]
    assert ready(*add_args(ready))["ok"]


IPTABLES_STUB = """
import json, os, sys
path, a = os.environ["RULES"], sys.argv[1:]
rules = json.load(open(path))
if a[0] == "-N":
    sys.exit(1)                                       # the chain exists
if a[:2] == ["-S", "DOCKER-USER"]:
    print("-N DOCKER-USER")
    print("".join(r + "\\n" for r in rules), end="")
    sys.exit(0)
if a[:3] == ["-I", "DOCKER-USER", "1"]:
    json.dump(["-A DOCKER-USER " + " ".join(a[3:])] + rules, open(path, "w"))
    sys.exit(0)
sys.exit(2)
"""


@pytest.mark.parametrize(
    "rules,inserted",
    [
        (["-A DOCKER-USER -s 10.0.0.0/8 -j ACCEPT", cell.IMDS_LINE, "-A DOCKER-USER -j RETURN"], True),
        ([], True),
        ([cell.IMDS_LINE, "-A DOCKER-USER -j RETURN"], False),
    ],
)
def test_the_firewall_script_puts_the_block_first(ready, tmp_path, rules, inserted):
    bindir, state = tmp_path / "bin", tmp_path / "rules.json"
    bindir.mkdir()
    (bindir / "iptables").write_text(f"#!{sys.executable}\n" + IPTABLES_STUB)
    os.chmod(bindir / "iptables", 0o755)
    state.write_text(json.dumps(rules))
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "RULES": str(state)}
    for _ in range(2):  # the second run (Docker started again) finds it first and adds nothing
        subprocess.run(["sh", str(ready.etc / cell.FIREWALL_SCRIPT)], env=env, check=True)
    after = json.loads(state.read_text())
    assert after[0] == cell.IMDS_LINE and len(after) == len(rules) + inserted


def migrate_then_fail(host, bad="v2.0.0"):
    """`bad` migrates the database and never answers /healthz; any other release is healthy."""
    d = host.root / "companies" / "boatyard"
    host.system.health["boatyard.tico.team"] = 503
    real = host.system.run

    def run(argv, **kw):
        if "up" in argv and "--project-name" in argv:
            if envfile.parse((d / ".env").read_text())["TICO_TAG"] == bad:
                (d / "data" / "hub.sqlite").write_text("db v2")
                host.system.health["boatyard.tico.team"] = 503
            else:
                host.system.health.clear()
        return real(argv, **kw)

    host.system.run = run
    return d


def test_cell_update_waits_for_migration_progress_before_starting_slack(ready):
    ready(*add_args(ready))
    ready("set-slack", "--company", "boatyard", "on")
    migrate_then_fail(ready)
    started = ready.system.monotonic()
    run = ready.system.run
    probes = []
    calls = len(ready.system.calls)

    def migration(argv, **kwargs):
        age = ready.system.monotonic() - started
        if argv[-4:] == ["ps", "-a", "-q", "server"]:
            return Result(0, "server-id\n")
        if argv[:2] == ["docker", "inspect"] and argv[-1] == "server-id":
            return Result(0, "running|0")
        if argv[-2:] == ["cat", cell.MIGRATION_PROGRESS]:
            probes.append(age)
            if age >= 9:
                ready.system.health.clear()
                return Result(1)
            return Result(0, str(int(age) + 1))
        if argv[-3:] == ["-d", "--no-deps", "slack"]:
            assert age >= 9
        return run(argv, **kwargs)

    ready.system.run = migration
    answer = ready("update", "--company", "boatyard", "--version", "v2.0.0", "--timeout", "3")
    assert answer["ok"] and answer["ready_ms"] >= 9000 and probes[-1] > 3
    assert any(argv[-3:] == ["-d", "--no-deps", "slack"] for argv in ready.system.calls[calls:])
    assert record(ready)["version"] == "v2.0.0" and "pending" not in record(ready)


@pytest.mark.parametrize("crashes", [False, True])
def test_cell_update_rolls_back_after_migration_progress_stalls_or_the_server_exits(ready, crashes):
    ready(*add_args(ready))
    db = migrate_then_fail(ready) / "data" / "hub.sqlite"
    db.write_text("db v1")
    run = ready.system.run

    def stalled(argv, **kwargs):
        if argv[-4:] == ["ps", "-a", "-q", "server"]:
            return Result(0, "server-id\n")
        if argv[:2] == ["docker", "inspect"] and argv[-1] == "server-id":
            return Result(0, "exited|0" if crashes else "running|0")
        if argv[-2:] == ["cat", cell.MIGRATION_PROGRESS]:
            return Result(0, "1234\n")
        return run(argv, **kwargs)

    ready.system.run = stalled
    answer = ready("update", "--company", "boatyard", "--version", "v2.0.0", "--timeout", "3")
    reason = "exited during start" if crashes else "migration progress stopped"
    assert answer["error"] == "update_failed" and reason in answer["detail"]
    assert db.read_text() == "db v1"


@pytest.mark.parametrize("how", ["start", "add"])
def test_updating_a_stopped_company_is_guarded_when_it_next_starts(ready, how):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    ready("stop", "--company", "boatyard")
    assert ready("update", "--company", "boatyard", "--version", "v2.0.0")["ok"]
    assert [p.name.endswith("-v1.2.3") for p in (d / "snapshots").iterdir()] == [True]
    assert record(ready)["pending"]["from"] == "v1.2.3"
    migrate_then_fail(ready)
    args = add_args(ready)
    del args[args.index("--version") : args.index("--version") + 2]
    answer = (
        ready("start", "--company", "boatyard", "--timeout", "1")
        if how == "start"
        else ready(*args[:-1], "--timeout", "1", "--json")
    )
    assert answer["error"] == "update_failed" and answer["version"] == "v1.2.3"
    assert (d / "data" / "hub.sqlite").read_text() == "db v1"
    assert envfile.parse((d / ".env").read_text())["TICO_TAG"] == "v1.2.3" and "pending" not in record(ready)
    assert ready("status", "--company", "boatyard")["state"] == "running"


def test_a_good_release_after_a_stopped_update_ends_the_pending_update(ready):
    ready(*add_args(ready))
    ready("stop", "--company", "boatyard")
    ready("update", "--company", "boatyard", "--version", "v1.4.0")
    assert ready("start", "--company", "boatyard")["version"] == "v1.4.0"
    assert "pending" not in record(ready)


def test_going_back_while_an_update_is_pending_restores_the_database(ready):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    ready("stop", "--company", "boatyard")
    ready("update", "--company", "boatyard", "--version", "v2.0.0")
    ready("update", "--company", "boatyard", "--version", "v2.1.0")  # still pending: the same snapshot
    assert len(list((d / "snapshots").iterdir())) == 1 and record(ready)["pending"]["from"] == "v1.2.3"
    answer = ready("update", "--company", "boatyard", "--version", "v1.2.3")
    assert answer["ok"] and answer["version"] == "v1.2.3" and "pending" not in record(ready)
    assert ready("status", "--company", "boatyard")["state"] == "stopped"


@pytest.mark.parametrize("stop", ["fails", "ignored"])
def test_a_rollback_never_replaces_the_database_under_a_running_server(ready, stop):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    migrate_then_fail(ready)
    inner = ready.system.run

    def run(argv, **kw):
        new_up = (
            any(c[-3:] == ["up", "-d", "--remove-orphans"] for c in ready.system.calls[-30:])
            and envfile.parse((d / ".env").read_text())["TICO_TAG"] == "v2.0.0"
        )
        if "stop" in argv and new_up:
            ready.system.calls.append(list(argv))
            return Result(1, "", "cannot stop") if stop == "fails" else Result(0)  # "ignored": still running
        return inner(argv, **kw)

    ready.system.run = run
    answer = ready("update", "--company", "boatyard", "--version", "v2.0.0", "--timeout", "1")
    assert answer["error"] == "rollback_failed" and "left as it is" in answer["detail"]
    assert answer["version"] == "v2.0.0"
    assert (d / "data" / "hub.sqlite").read_text() == "db v2"  # untouched while it may still run


@pytest.mark.parametrize("copy", ["interrupted", "whole", "no room for both"])
def test_a_rollback_swaps_the_database_in_whole_and_drops_litestreams_record(ready, copy, monkeypatch):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    (d / "data" / ".hub.sqlite-litestream").mkdir()  # Litestream's record of the database it follows
    (ready.tmp / "host-file").write_text("root's file")
    (d / "data" / ".hub.sqlite.restoring").symlink_to(ready.tmp / "host-file")  # left by the server
    migrate_then_fail(ready)
    real_copyfileobj = shutil.copyfileobj

    def copyfileobj(src, dst, *a, **kw):
        if "/snapshots/" in str(getattr(src, "name", "")) and copy == "interrupted":
            dst.write(b"db")  # half written, then the disk fills
            raise OSError(28, "No space left on device")
        return real_copyfileobj(src, dst, *a, **kw)

    monkeypatch.setattr(shutil, "copyfileobj", copyfileobj)
    inner = ready.system.run

    def run(argv, **kw):
        if copy == "no room for both" and "up" in argv and "--project-name" in argv:
            if envfile.parse((d / ".env").read_text())["TICO_TAG"] == "v2.0.0":
                ready.system.free = 1000  # the migration took the room: the rollback copies in place
        return inner(argv, **kw)

    ready.system.run = run
    answer = ready("update", "--company", "boatyard", "--version", "v2.0.0", "--timeout", "1")
    assert not list((d / "data").glob("*.restoring"))
    assert (ready.tmp / "host-file").read_text() == "root's file"
    if copy == "interrupted":
        assert answer["error"] == "rollback_failed" and "No space left" in answer["detail"]
        assert (d / "data" / "hub.sqlite").read_text() == "db v2"  # the migrated database, whole
    else:
        assert answer["error"] == "update_failed" and answer["version"] == "v1.2.3"
        assert (d / "data" / "hub.sqlite").read_text() == "db v1"
        assert not (d / "data" / ".hub.sqlite-litestream").exists()


@pytest.mark.parametrize("old_up", ["fails", "unhealthy"])
def test_a_rollback_says_when_the_old_release_does_not_come_back(ready, old_up):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    ready.system.health["boatyard.tico.team"] = 503  # neither release answers
    inner = ready.system.run

    def run(argv, **kw):
        if (
            old_up == "fails"
            and "up" in argv
            and "--project-name" in argv
            and envfile.parse((d / ".env").read_text())["TICO_TAG"] == "v1.2.3"
        ):
            return Result(1, "", "no space left on device")
        return inner(argv, **kw)

    ready.system.run = run
    answer = ready("update", "--company", "boatyard", "--version", "v2.0.0", "--timeout", "1")
    assert answer["error"] == "rollback_failed" and answer["version"] == "v1.2.3"
    assert ("starting it failed: no space left" if old_up == "fails" else "does not answer") in answer["detail"]
    assert (d / "data" / "hub.sqlite").read_text() == "db v1"


def test_add_with_another_release_points_to_update(ready):
    ready(*add_args(ready))
    n = len(ready.system.calls)
    args = add_args(ready)
    args[args.index("--version") + 1] = "v1.3.0"
    answer = ready(*args)
    assert answer["error"] == "use_update" and "cell update --company boatyard --version v1.3.0" in answer["detail"]
    assert envfile.parse((ready.root / "companies" / "boatyard" / ".env").read_text())["TICO_TAG"] == "v1.2.3"
    assert not any("up" in c for c in ready.system.calls[n:])


@pytest.mark.parametrize("step", ["stop", "snapshot"])
def test_a_failed_stop_or_snapshot_leaves_the_old_release_running(ready, step, monkeypatch):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    env_before = (d / ".env").read_text()
    calls_before = len(ready.system.calls)
    if step == "stop":
        ready.system.fail["stop server"] = Result(1, "", "daemon busy")
    else:  # the online copy and then the stopped server's copy both fail
        ready.system.fail["exec -T server"] = Result(137, "", "")

        def copy2(*a, **kw):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(shutil, "copy2", copy2)
    answer = ready("update", "--company", "boatyard", "--version", "v2.0.0")
    assert answer["error"] == f"{step}_failed" and "still on v1.2.3" in answer["detail"]
    assert answer["version"] == "v1.2.3" and (d / ".env").read_text() == env_before
    assert record(ready)["version"] == "v1.2.3" and "pending" not in record(ready)
    assert ready.system.calls[-1][-3:] == ["up", "-d", "--remove-orphans"]
    assert any("stop" in c for c in ready.system.calls[calls_before:])
    assert not (d / "snapshots").exists() or not any((d / "snapshots").iterdir())


def _old_snapshots(d, n=cell.SNAPSHOTS_KEPT):
    names = [f"2026121{i}T000000Z-v1.2.{i}" for i in range(n)]
    for name in names:
        (d / "snapshots" / name).mkdir(parents=True)
        (d / "snapshots" / name / "hub.sqlite").write_text("old")
    return names


def test_an_online_snapshot_killed_by_the_memory_limit_falls_back_to_the_stopped_copy(ready):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    old = _old_snapshots(d)
    ready.system.fail["exec -T server"] = Result(137, "", "")  # OOM-killed inside the server's cgroup
    answer = ready("update", "--company", "boatyard", "--version", "v1.3.0")
    assert answer["ok"] and answer["version"] == "v1.3.0" and "exit 137" in answer["online_snapshot_failed"]
    (snap,) = {p.name for p in (d / "snapshots").iterdir()} - set(old)
    assert (d / "snapshots" / snap / "hub.sqlite").read_text() == "db v1"
    assert sorted(p.name for p in (d / "snapshots").iterdir()) == sorted([*old[1:], snap])  # pruned after the copy


def test_an_online_snapshot_that_runs_out_of_time_changes_nothing(ready):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    n = len(ready.system.calls)
    ready.system.fail["exec -T server"] = Result(124, "", "docker: timed out after 300s")
    answer = ready("update", "--company", "boatyard", "--version", "v1.3.0")
    assert answer["error"] == "snapshot_failed" and "still on v1.2.3" in answer["detail"]
    assert not any("stop" in c for c in ready.system.calls[n:])  # the copy would take as long, with the server down


def test_a_rollback_restores_a_snapshot_whose_commits_are_in_its_wal(ready):
    import sqlite3

    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    db = d / "data" / "hub.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)  # as the server leaves it (hubdb)
    conn.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO items VALUES(1, 'in the wal')")
    conn.commit()
    conn.close()
    assert (d / "data" / "hub.sqlite-wal").stat().st_size > 0
    ready.system.fail["exec -T server"] = Result(137, "", "")  # the stopped server's copy: database and WAL
    ready.system.health["boatyard.tico.team"] = 503
    real = ready.system.run

    def run(argv, **kw):
        if "up" in argv and "--project-name" in argv:
            if envfile.parse((d / ".env").read_text())["TICO_TAG"] == "v2.0.0":
                c = sqlite3.connect(db)
                c.execute("INSERT INTO items VALUES(2, 'migrated')")
                c.commit()
                c.close()
            else:
                ready.system.health.clear()
        return real(argv, **kw)

    ready.system.run = run
    answer = ready("update", "--company", "boatyard", "--version", "v2.0.0", "--timeout", "1")
    assert answer["error"] == "update_failed" and answer["version"] == "v1.2.3"
    restored = sqlite3.connect(db)
    assert restored.execute("SELECT id, name FROM items").fetchall() == [(1, "in the wal")]
    restored.close()


def test_a_failed_snapshot_keeps_the_snapshots_there_were(ready, monkeypatch):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    old = _old_snapshots(d)
    ready.system.fail["exec -T server"] = Result(137, "", "")

    def copy2(*a, **kw):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(shutil, "copy2", copy2)
    answer = ready("update", "--company", "boatyard", "--version", "v1.3.0")
    assert answer["error"] == "snapshot_failed" and "still on v1.2.3" in answer["detail"]
    assert sorted(p.name for p in (d / "snapshots").iterdir()) == old


def test_the_online_snapshot_timeout_counts_the_wal(ready):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    with open(d / "data" / "hub.sqlite-wal", "wb") as f:
        f.truncate(10 << 30)  # sparse: 10 GB of WAL beside a tiny database
    timeouts = []
    inner = ready.system.run

    def run(argv, **kw):
        if "exec" in argv:
            timeouts.append(kw.get("timeout"))
        return inner(argv, **kw)

    ready.system.run = run
    assert ready("update", "--company", "boatyard", "--version", "v1.3.0")["ok"]
    assert len(timeouts) == 1 and timeouts[0] >= 10 * cell.SNAPSHOT_SECONDS_PER_GB


def test_update_snapshots_online_before_stopping_and_rolls_back_real_wal_db(ready):
    import sqlite3

    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    db_path = d / "data" / "hub.sqlite"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE items(id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO items VALUES(1, 'before-upgrade')")
    conn.commit()
    conn.close()

    calls_before = len(ready.system.calls)
    answer = ready("update", "--company", "boatyard", "--version", "v1.3.0", "--json")
    assert answer["ok"] and answer["version"] == "v1.3.0"
    new_calls = ready.system.calls[calls_before:]
    exec_idx = next(i for i, c in enumerate(new_calls) if "exec" in c and "-T" in c)
    stop_idx = next(i for i, c in enumerate(new_calls) if "stop" in c)
    assert exec_idx < stop_idx, "online snapshot must complete before stopping the server"
    # Verify the online snapshot is a clean standalone SQLite file (no stale -wal/-shm copied).
    (snap_dir,) = list((d / "snapshots").iterdir())
    assert sorted(p.name for p in snap_dir.iterdir()) == ["hub.sqlite"]
    snap_conn = sqlite3.connect(snap_dir / "hub.sqlite")
    assert snap_conn.execute("SELECT id, name FROM items").fetchall() == [(1, "before-upgrade")]
    snap_conn.close()

    # Failed upgrade mutates the WAL DB, then rollback restores the clean online snapshot without stale WAL sidecars.
    ready.system.health["boatyard.tico.team"] = 503
    real_run = ready.system.run

    def migrating(argv, **kw):
        if "up" in argv and "--project-name" in argv:
            env = envfile.parse((d / ".env").read_text())
            if env["TICO_TAG"] == "v2.0.0":
                c = sqlite3.connect(db_path)
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("INSERT INTO items VALUES(2, 'bad-migration')")
                c.commit()
                c.close()
            else:
                ready.system.health.clear()
        return real_run(argv, **kw)

    ready.system.run = migrating
    failed = ready("update", "--company", "boatyard", "--version", "v2.0.0", "--timeout", "1")
    assert failed["ok"] is False and failed["error"] == "update_failed" and failed["version"] == "v1.3.0"
    restored = sqlite3.connect(db_path)
    assert restored.execute("SELECT id, name FROM items").fetchall() == [(1, "before-upgrade")]
    restored.close()
    assert not (d / "data" / "hub.sqlite-wal").exists() or (d / "data" / "hub.sqlite-wal").stat().st_size == 0


def test_online_snapshot_script_runs_single_wal_snapshot_with_concurrent_writer(tmp_path):
    """Run cell.ONLINE_SNAPSHOT_SCRIPT against a real WAL SQLite DB, a page at a time, while a writer never stops
    committing: the copy keeps to the snapshot it began with, so it does not start over at each commit."""
    import sqlite3
    import threading

    db = tmp_path / "hub.sqlite"
    part = tmp_path / ".snapshot-test.sqlite.part"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE log(id INTEGER PRIMARY KEY, val TEXT)")
    conn.executemany("INSERT INTO log VALUES(?, ?)", [(i, f"row-{i}" * 40) for i in range(500)])
    conn.commit()
    conn.close()

    stop = threading.Event()
    writes = []

    def writer():
        w = sqlite3.connect(db, timeout=30)
        i = 500
        while not stop.is_set():
            w.execute("INSERT INTO log VALUES(?, ?)", (i, f"concurrent-{i}"))
            w.commit()
            writes.append(i)
            i += 1
        w.close()

    t = threading.Thread(target=writer)
    t.start()
    script = cell.ONLINE_SNAPSHOT_SCRIPT.replace('"/data/hub.sqlite"', repr(str(db))).replace("16 << 20", "4096")
    try:
        res = subprocess.run(
            [sys.executable, "-c", script, str(part), "20"], capture_output=True, text=True, timeout=30
        )
    finally:
        stop.set()
        t.join(5)
    assert res.returncode == 0, res.stderr
    assert part.is_file()
    check = sqlite3.connect(part)
    assert check.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    count = check.execute("SELECT count(*) FROM log").fetchone()[0]
    pages = check.execute("PRAGMA page_count").fetchone()[0]
    check.close()
    assert pages > 20 and 500 <= count <= 500 + len(writes)


def test_a_snapshot_that_runs_out_of_memory_is_not_kept(tmp_path):
    import sqlite3

    db, part = tmp_path / "hub.sqlite", tmp_path / ".snapshot-test.sqlite.part"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE log(id INTEGER PRIMARY KEY)")
    conn.close()
    script = cell.ONLINE_SNAPSHOT_SCRIPT.replace('"/data/hub.sqlite"', repr(str(db)))
    script = script.replace("os.fsync(fd)", "raise MemoryError")
    res = subprocess.run([sys.executable, "-c", script, str(part), "20"], capture_output=True, text=True, timeout=30)
    assert res.returncode == 1 and "MemoryError" in res.stderr
    assert not part.exists()


def _cores(host, *names, fresh=()):
    """core folders under the host's /opt/tico-cell, all older than cell.FRESH_S except `fresh`."""
    base = host.etc / cell.CORES
    old = time.time() - cell.FRESH_S - 60
    for name in (*names, *fresh):
        (base / name / "setup").mkdir(parents=True)
        if name not in fresh:
            os.utime(base / name, (old, old))
    return base


def _tags(host):
    return sorted(i.split(":", 1)[1] for i in host.system.images if i.startswith(cell.SERVER_IMAGE + ":"))


def test_a_successful_update_removes_the_releases_nothing_needs(ready):
    ready(*add_args(ready))
    ready.system.images |= {f"{cell.SERVER_IMAGE}:{t}" for t in ("v1.0.0", "v1.2.2", "v2.0.0", "latest")}
    base = _cores(
        ready,
        "core-v0.9.0",  # nothing needs it
        "core-v1.0.0",  # stats-core's target
        "core-v1.1.0",  # a unit's WorkingDirectory
        "core-v1.2.3",  # the release before: no longer needed once the update is healthy
        "core-v2.0.0",  # newer than every company's: an update on its way in
        ".core-v1.9.0.x1",  # an installer's staging folder: its installer's to remove
        ".prune-core-v0.1.0.7",  # an interrupted removal
        fresh=["core-v1.1.5"],  # just installed: maybe a running update's
    )
    (base / "stats-core").symlink_to("/opt/tico-cell/core-v1.0.0")
    unit = ready.etc / cell.UNIT_DIR / "tico-demo-rotate.service"
    unit.parent.mkdir(parents=True, exist_ok=True)
    unit.write_text("[Service]\nWorkingDirectory=/opt/tico-cell/core-v1.1.0\n")
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    assert ready("update", "--company", "boatyard", "--version", "v1.3.0")["ok"]
    assert _tags(ready) == ["latest", "v1.3.0", "v2.0.0"]
    assert sorted(p.name for p in base.iterdir()) == [
        ".core-v1.9.0.x1",
        "core-v1.0.0",
        "core-v1.1.0",
        "core-v1.1.5",
        "core-v2.0.0",
        "stats-core",
    ]
    assert ready("prune") == {"ok": True, "images_removed": 0, "cores_removed": 0}  # nothing left to remove


def test_prune_keeps_every_core_init_ran_from(ready, monkeypatch):
    """HQ runs each command for a host from the core it installed (and ran init from), even after a newer init."""
    for core in ("core-v1.0.0", "core-v1.1.0"):
        monkeypatch.setattr(cell, "own_core", lambda core=core: core)
        assert ready("init", "--json")["ok"]
    monkeypatch.undo()
    assert json.loads((ready.root / "cell.json").read_text())["init_cores"] == ["core-v1.0.0", "core-v1.1.0"]
    # A host set up before init_cores: the core its units named stays pinned when init rewrites them.
    unit = ready.etc / cell.UPDATER_UNIT
    unit.write_text(unit.read_text() + "\nWorkingDirectory=/opt/tico-cell/core-v0.9.5\n")
    assert ready("init", "--json")["ok"]
    assert "core-v0.9.5" in json.loads((ready.root / "cell.json").read_text())["init_cores"]
    ready(*add_args(ready))
    base = _cores(ready, "core-v0.9.0", "core-v1.0.0", "core-v1.1.0")
    assert ready("prune") == {"ok": True, "images_removed": 0, "cores_removed": 1}
    assert sorted(p.name for p in base.iterdir()) == ["core-v1.0.0", "core-v1.1.0"]


def test_prune_keeps_a_pending_rollback_and_removes_nothing_without_a_company(ready):
    ready.system.images |= {f"{cell.SERVER_IMAGE}:v1.0.0"}
    _cores(ready, "core-v1.0.0")
    assert ready("prune") == {"ok": True, "images_removed": 0, "cores_removed": 0}
    ready(*add_args(ready))
    ready("stop", "--company", "boatyard")
    (ready.root / "companies" / "boatyard" / "data" / "hub.sqlite").write_text("db v1")
    assert ready("update", "--company", "boatyard", "--version", "v1.3.0")["ok"]  # stopped: the update stays pending
    assert record(ready)["pending"]["from"] == "v1.2.3"
    assert _tags(ready) == ["v1.2.3", "v1.3.0"]
    assert not (ready.etc / cell.CORES / "core-v1.0.0").exists()
    # An update its updater has under way keeps its target, though the record does not name it yet.
    ready.system.images |= {f"{cell.SERVER_IMAGE}:v1.2.5", f"{cell.SERVER_IMAGE}:v1.2.4"}
    status = ready.root / "companies" / "boatyard" / "updater-status.json"
    status.write_text(json.dumps({"state": "pulling", "from": "v1.3.0", "to": "v1.2.5"}))
    ready("prune")
    assert _tags(ready) == ["v1.2.3", "v1.2.5", "v1.3.0"]


def test_a_snapshot_the_disk_cannot_hold_makes_room_first_then_is_refused(ready):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    for name in ("20260101T000000Z-v1.0.0", "20260102T000000Z-v1.1.0"):
        (d / "snapshots" / name).mkdir(parents=True)
    ready.system.images.add(f"{cell.SERVER_IMAGE}:v1.0.0")
    ready.system.free = cell.SNAPSHOT_SPARE  # less than the database and the spare
    env_before = (d / ".env").read_text()
    answer = ready("update", "--company", "boatyard", "--version", "v2.0.0")
    assert answer["error"] == "disk_full" and "still on v1.2.3" in answer["detail"]
    assert (d / ".env").read_text() == env_before and "pending" not in record(ready)
    assert _tags(ready) == ["v1.2.3", "v2.0.0"]  # room was made first; the release being pulled for kept
    assert [p.name for p in (d / "snapshots").iterdir()] == ["20260102T000000Z-v1.1.0"]  # the oldest went first
    ready.system.free = 1 << 50
    assert ready("update", "--company", "boatyard", "--version", "v2.0.0")["ok"]
    names = sorted(p.name for p in (d / "snapshots").iterdir())
    assert len(names) == cell.SNAPSHOTS_KEPT and names[0] == "20260102T000000Z-v1.1.0" and names[1].endswith("-v1.2.3")


@pytest.mark.parametrize("argv", [["stop"], ["start"], ["sleep"], ["wake"], ["update", "--version", "v1.3.0"]])
def test_commands_read_the_record_once_they_hold_its_lock(ready, argv):
    ready(*add_args(ready))
    fd = os.open(ready.root / "locks" / "company-boatyard.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    real = ready.system.sleep

    def sleep(seconds):  # while it waits for the lock, another command removes the company
        nonlocal fd
        if fd is not None:
            path = ready.root / "companies" / "boatyard" / "company.json"
            path.write_text(json.dumps({**json.loads(path.read_text()), "state": "removed"}))
            os.close(fd)
            fd = None
        real(seconds)

    ready.system.sleep = sleep
    answer = ready(argv[0], "--company", "boatyard", *argv[1:])
    assert answer["error"] == "not_found" and record(ready)["state"] == "removed"


# --- moving an existing install in: own domain, aliases, carried settings, its data -------------------------------


def move_args(host, *extra, slug="ticoteam", domain="hub.tico.team"):
    host.system.hosts[domain] = slug
    args = add_args(host, slug)
    args[args.index("--domain") + 1] = domain
    return [*args[:-1], "--own-domain", *extra, "--json"]


def test_an_own_domain_needs_the_flag(ready):
    args = move_args(ready)
    without = [a for a in args if a != "--own-domain"]
    assert ready(*without)["error"] == "bad_domain"
    assert not (ready.root / "companies" / "ticoteam").exists()
    answer = ready(*args)
    assert answer["ok"] and answer["url"] == "https://hub.tico.team"
    env = envfile.parse((ready.root / "companies" / "ticoteam" / ".env").read_text())
    assert env["TICO_DOMAIN"] == "hub.tico.team"
    assert (
        "http://hub.tico.team:8080, http://ticoteam-visuals.tico.team:8080 {\n\treverse_proxy 127.0.0.1:20000"
        in (ready.root / "router" / "Caddyfile").read_text()
    )


def test_an_own_domain_company_can_be_hosted_own(ready):
    answer = ready(*move_args(ready, "--hosted", "own", slug="acme", domain="portal.acme.example"))
    assert answer["ok"] and answer["url"] == "https://portal.acme.example"
    env = envfile.parse((ready.root / "companies" / "acme" / ".env").read_text())
    assert env["TICO_HOSTED"] == "own" and env["TICO_DOMAIN"] == "portal.acme.example"
    assert env["TICO_AUTH_PROXY"] == "oidc" and len(env["TICO_OWNER_LINK_HASH"]) == 64


@pytest.mark.parametrize(
    "bad",
    [
        "tico.team",
        "10.0.0.1",
        "localhost",
        "*.tico.team",
        "hub_x.example.com",
        "hub-.example.com",
        "hub..example.com",
        "cell-health.invalid",
        "https://hub.example.com",
    ],
)
def test_own_domains_and_aliases_are_plain_hostnames(ready, bad):
    args = move_args(ready)
    args[args.index("--domain") + 1] = bad
    assert ready(*args)["error"] == "bad_domain"
    assert ready(*move_args(ready, "--alias", bad))["error"] == "bad_domain"
    assert not (ready.root / "companies" / "ticoteam").exists()


def test_alias_rules(ready):
    assert ready(*move_args(ready, "--alias", "hub.tico.team"))["error"] == "bad_domain"
    assert (
        ready(*move_args(ready, "--alias", "runner.tico.team", "--alias", "runner.tico.team"))["error"] == "bad_domain"
    )
    six = [x for i in range(6) for x in ("--alias", f"a{i}.example.com")]
    assert ready(*move_args(ready, *six))["error"] == "bad_args"
    assert not (ready.root / "companies" / "ticoteam").exists()


def test_no_host_belongs_to_two_companies(ready):
    ready(*add_args(ready, "boatyard"))
    answer = ready(*move_args(ready, "--alias", "boatyard.tico.team"))
    assert answer["error"] == "domain_taken" and "boatyard" in answer["detail"]
    assert ready(*move_args(ready, "--alias", "runner.tico.team"))["ok"]
    # Another company's own domain or new name cannot take an alias of ticoteam's.
    assert ready(*move_args(ready, slug="other", domain="runner.tico.team"))["error"] == "domain_taken"
    assert ready(*add_args(ready, "runner2"))["ok"]
    # A removed company's hosts are free again.
    ready("remove", "--company", "ticoteam", "--keep-data")
    assert ready(*move_args(ready, slug="other", domain="runner.tico.team"))["ok"]


def test_aliases_are_kept_replaced_and_shown(ready):
    first = move_args(ready, "--alias", "runner.tico.team", "--alias", "hub.ticofiles.com")
    assert ready(*first)["ok"]
    assert record(ready, "ticoteam")["aliases"] == ["runner.tico.team", "hub.ticofiles.com"]
    caddy = (ready.root / "router" / "Caddyfile").read_text()
    assert (
        "http://hub.tico.team:8080, http://runner.tico.team:8080, http://hub.ticofiles.com:8080, "
        "http://ticoteam-visuals.tico.team:8080 {\n"
        "\treverse_proxy 127.0.0.1:20000"
    ) in caddy
    again = ready(*move_args(ready))  # left out: kept
    assert again["changed"] is False and record(ready, "ticoteam")["aliases"] == [
        "runner.tico.team",
        "hub.ticofiles.com",
    ]
    assert ready("list")["companies"][0]["aliases"] == ["runner.tico.team", "hub.ticofiles.com"]
    assert ready("status", "--company", "ticoteam")["aliases"] == ["runner.tico.team", "hub.ticofiles.com"]
    ready(*move_args(ready, "--alias", "runner.tico.team"))  # given: replaces
    assert record(ready, "ticoteam")["aliases"] == ["runner.tico.team"]
    assert "hub.ticofiles.com" not in (ready.root / "router" / "Caddyfile").read_text()
    ready(*move_args(ready, "--alias", ""))  # "" alone: none
    assert "aliases" not in record(ready, "ticoteam")
    assert ready("status", "--company", "ticoteam")["aliases"] == []


# the visuals host: live chat pages need a visual origin apart from the app's


def test_a_company_gets_a_visuals_host_of_its_own(ready):
    assert ready(*add_args(ready))["ok"]
    assert record(ready)["visual_host"] == "boatyard-visuals.tico.team"
    assert env_of(ready)["TICO_VISUAL_ORIGIN"] == "https://boatyard-visuals.tico.team"
    assert "http://boatyard-visuals.tico.team:8080" in caddyfile(ready)
    assert ready("update", "--company", "boatyard", "--version", "v1.3.0")["ok"]
    assert env_of(ready)["TICO_VISUAL_ORIGIN"] == "https://boatyard-visuals.tico.team"


def test_update_never_adds_a_visuals_host_to_a_company_without_one(ready):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    old = record(ready)
    del old["visual_host"]
    (d / "company.json").write_text(json.dumps(old))
    env = env_of(ready)
    del env["TICO_VISUAL_ORIGIN"]
    (d / ".env").write_text(envfile.render(env))
    for version in ("v1.2.3", "v1.3.0"):  # the same release (files rewritten) and a new one
        assert ready("update", "--company", "boatyard", "--version", version)["ok"]
        assert "visual_host" not in record(ready) and "TICO_VISUAL_ORIGIN" not in env_of(ready)


def test_a_carried_visual_origin_wins_and_adds_no_host(ready):
    carried = secret_file(ready.tmp, "old.env", "TICO_VISUAL_ORIGIN=https://visuals.boatyard.example")
    answer = ready(*add_args(ready, "boatyard", "--alias", "visuals.boatyard.example", "--env-file", carried))
    assert answer["ok"] and answer["ignored"] == []
    assert "visual_host" not in record(ready) and "boatyard-visuals" not in caddyfile(ready)
    assert env_of(ready)["TICO_VISUAL_ORIGIN"] == "https://visuals.boatyard.example"
    assert ready(*add_args(ready))["changed"] is False  # extra.env still carries it


def test_an_older_company_gains_its_visuals_host_on_add_whatever_its_aliases(ready):
    ready(*add_args(ready))
    # As an older core left it: no visuals host in its record, .env or router.
    d = ready.root / "companies" / "boatyard"
    old = record(ready)
    del old["visual_host"]
    (d / "company.json").write_text(json.dumps(old))
    env = env_of(ready)
    del env["TICO_VISUAL_ORIGIN"]
    (d / ".env").write_text(envfile.render(env))
    (ready.root / "router" / "Caddyfile").write_text(cell.router_config([old]))
    answer = ready(*add_args(ready, "boatyard", "--alias", "runner.boatyard.example"))  # a new list
    assert answer["changed"] is True and record(ready)["visual_host"] == "boatyard-visuals.tico.team"
    assert env_of(ready)["TICO_VISUAL_ORIGIN"] == "https://boatyard-visuals.tico.team"
    assert (
        "http://boatyard.tico.team:8080, http://runner.boatyard.example:8080, http://boatyard-visuals.tico.team:8080 {"
    ) in caddyfile(ready)
    assert ready(*add_args(ready))["changed"] is False
    ready(*add_args(ready, "boatyard", "--alias", ""))  # cleared: the visuals host stays
    assert "http://boatyard.tico.team:8080, http://boatyard-visuals.tico.team:8080 {" in caddyfile(ready)


def test_a_visuals_host_is_never_another_companys_host(ready):
    ready(*add_args(ready))
    answer = ready(*move_args(ready, slug="other", domain="boatyard-visuals.tico.team"))
    assert answer == {"ok": False, "error": "domain_taken", "detail": "boatyard-visuals.tico.team belongs to boatyard"}
    assert not (ready.root / "companies" / "other").exists()
    ready("remove", "--company", "boatyard")
    assert ready(*move_args(ready, slug="other", domain="boatyard-visuals.tico.team"))["ok"]
    answer = ready(*add_args(ready, "boatyard"))
    assert answer["error"] == "domain_taken" and "belongs to other" in answer["detail"]


def test_a_new_slug_never_ends_in_visuals(ready):
    answer = ready(*add_args(ready, "acme-visuals"))
    assert answer["error"] == "reserved_name" and "-visuals" in answer["detail"]
    assert not (ready.root / "companies" / "acme-visuals").exists()


# the tunnel


def test_tunnel_config_lists_hosts_the_wildcard_misses_first():
    companies = [
        {"domain": "hub.tico.team", "aliases": ["runner.tico.team", "hub.ticofiles.com"]},
        {"domain": "portal.acme.example", "aliases": ["a.b.tico.team"]},
        {"domain": "boatyard.tico.team"},
    ]
    hosts = cell.tunnel_hosts("tico.team", companies)
    assert hosts == ["a.b.tico.team", "hub.ticofiles.com", "portal.acme.example"]
    text = cell.tunnel_config("tico.team", hosts)
    assert (
        text.index('"hub.ticofiles.com"')
        < text.index('"portal.acme.example"')
        < text.index('"*.tico.team"')
        < text.index("http_status:404")
    )
    assert text.count("service: http://127.0.0.1:8080") == 4
    # Without such hosts: the file every cell already has, so upgrading restarts nothing.
    assert cell.tunnel_config("tico.team") == (
        "# Written by `python3 -m setup cell init`: every company's name to the router; anything else a 404.\n"
        "ingress:\n  - hostname: \"*.tico.team\"\n    service: http://127.0.0.1:8080\n  - service: http_status:404\n"
    )


@pytest.fixture
def tunneled(host):
    assert host("init", "--tunnel-token-file", secret_file(host.tmp, "token", TOKEN), "--json")["ok"]
    return host


def restarts(host, since):
    return sum(1 for c in host.system.calls[since:] if c[-2:] == ["restart", "tunnel"] and cell.EDGE_PROJECT in c)


def test_the_tunnel_restarts_only_when_its_routes_change(tunneled):
    routes = tunneled.root / "tunnel" / "cloudflared.yml"
    plain = routes.read_text()
    n = len(tunneled.system.calls)
    tunneled(*add_args(tunneled, "boatyard"))  # under the wildcard: nothing to add
    assert restarts(tunneled, n) == 0 and routes.read_text() == plain
    n = len(tunneled.system.calls)
    tunneled.system.chowns.clear()
    assert tunneled(*move_args(tunneled, "--alias", "runner.tico.team", "--alias", "hub.ticofiles.com"))["changed"]
    text = routes.read_text()
    assert '"hub.ticofiles.com"' in text and '"runner.tico.team"' not in text and '"hub.tico.team"' not in text
    assert text.index('"hub.ticofiles.com"') < text.index('"*.tico.team"')
    assert restarts(tunneled, n) == 1 and (str(routes), 65532, 65532) in tunneled.system.chowns
    n = len(tunneled.system.calls)
    assert tunneled(*move_args(tunneled))["changed"] is False  # the same again
    assert tunneled("init", "--json")["changed"] == []  # init writes the same routes
    assert restarts(tunneled, n) == 0 and routes.read_text() == text
    tunneled("remove", "--company", "ticoteam")
    assert routes.read_text() == plain and restarts(tunneled, n) == 1


def test_a_tunnel_that_fails_to_restart_gets_its_old_routes_back(tunneled):
    routes = tunneled.root / "tunnel" / "cloudflared.yml"
    plain = routes.read_text()
    tunneled.system.fail["restart tunnel"] = Result(1, "", "Error response from daemon")
    answer = tunneled(*move_args(tunneled, "--alias", "hub.ticofiles.com"))
    assert answer["error"] == "docker_failed" and "tunnel" in answer["detail"]
    assert routes.read_text() == plain
    tunneled.system.fail.clear()
    n = len(tunneled.system.calls)
    assert tunneled(*move_args(tunneled))["ok"] and restarts(tunneled, n) == 1  # the next run tries again
    assert '"hub.ticofiles.com"' in routes.read_text()


def test_without_a_tunnel_the_routes_are_written_but_nothing_restarts(ready):
    ready(*move_args(ready, slug="acme", domain="portal.acme.example"))
    assert '"portal.acme.example"' in (ready.root / "tunnel" / "cloudflared.yml").read_text()
    assert restarts(ready, 0) == 0


# routes: a service on the host that is not a company (the public demo)

DEMO = [
    "route",
    "set",
    "--name",
    "demo",
    "--host",
    "demo.tico.team",
    "--host",
    "demo.tico.dev",
    "--port",
    "19081",
    "--port",
    "19082",
    "--noindex",
    "--json",
]


def test_a_route_goes_to_its_first_healthy_port_and_is_never_indexed():
    route = {"name": "demo", "hosts": ["demo.tico.team", "demo.tico.dev"], "ports": [19081, 19082], "noindex": True}
    plain = cell.router_config([{"domain": "a.tico.team", "port": 20000}])
    text = cell.router_config([{"domain": "a.tico.team", "port": 20000}], [route])
    block = text[text.index("http://demo.tico.team:8080, http://demo.tico.dev:8080 {") : text.index("http://:8080 {")]
    assert text.replace(block, "") == plain  # the companies' blocks are untouched
    assert "reverse_proxy 127.0.0.1:19081 127.0.0.1:19082 {" in block and "lb_policy first" in block
    assert "health_uri /healthz" in block and "lb_try_duration 30s" in block
    assert block.count('header X-Robots-Tag "noindex, nofollow"') == 2  # answers and the hold's 503
    assert 'respond "User-agent: *\nDisallow: /\n" 200' in block
    one = cell.router_config([], [{**route, "ports": [19081], "noindex": False}])
    assert "lb_policy" not in one and "X-Robots-Tag" not in one and "robots.txt" not in one


def test_route_set_is_kept_by_every_later_router_write_and_remove_drops_it(tunneled):
    routes = tunneled.root / "tunnel" / "cloudflared.yml"
    plain = routes.read_text()
    n = len(tunneled.system.calls)
    answer = tunneled(*DEMO[:-1], "--router-only", "--json")
    assert answer == {
        "ok": True,
        "route": "demo",
        "changed": True,
        "router": True,
        "tunnel": False,
        "tunnel_pending": True,
    }
    assert routes.read_text() == plain and restarts(tunneled, n) == 0  # --router-only: no tunnel restart
    caddy = tunneled.root / "router" / "Caddyfile"
    assert "http://demo.tico.team:8080, http://demo.tico.dev:8080" in caddy.read_text()
    tunneled(*add_args(tunneled, "alpha"))  # a company's add keeps the route
    assert "demo.tico.dev" in caddy.read_text() and '"demo.tico.dev"' in routes.read_text()
    assert tunneled("route", "list", "--json")["routes"][0]["ports"] == [19081, 19082]
    n = len(tunneled.system.calls)
    assert tunneled(*DEMO)["changed"] is False and restarts(tunneled, n) == 0
    answer = tunneled("route", "remove", "--name", "demo", "--json")
    assert answer["changed"] and answer["tunnel"] and restarts(tunneled, n) == 1
    assert "demo.tico" not in caddy.read_text() and routes.read_text() == plain


def test_route_and_company_hosts_never_overlap(ready):
    ready(*add_args(ready, "alpha"))
    assert (
        ready("route", "set", "--name", "demo", "--host", "alpha.tico.team", "--port", "19081", "--json")["error"]
        == "domain_taken"
    )
    assert ready(*DEMO)["ok"]
    args = add_args(ready, "demo")
    assert ready(*args)["error"] == "domain_taken"  # demo.tico.team is the route's


def test_if_router_current_refuses_a_router_this_checkout_did_not_write(ready):
    ready(*add_args(ready, "alpha"))
    assert ready(*DEMO, "--if-router-current")["ok"]  # this checkout's file, with or without routes
    path = ready.root / "router" / "Caddyfile"
    newer = path.read_text() + "# a newer core's block\n"
    path.write_text(newer)
    assert ready(*DEMO, "--if-router-current")["error"] == "router_changed"
    assert path.read_text() == newer


@pytest.mark.parametrize("extra", [["--port", "8080"], ["--port", "20001"], ["--port", "80"], []])
def test_route_ports_stay_clear_of_the_cells_own(ready, extra):
    answer = ready("route", "set", "--name", "demo", "--host", "demo.tico.team", *extra, "--json")
    assert answer["error"] == "bad_args"


# carried settings

CARRIED = (
    "# from hub.tico.team's .env\n"
    "TICO_RUNNER_URL=https://runner.tico.team\nTICO_VISUAL_ORIGIN=https://hub.ticofiles.com\n"
    "TICO_BLOB_BUCKET=tico-team-blobs\nTICO_BLOB_REGION=us-west-2\nTICO_INBOUND_KEY=inbound-" + "k" * 30 + "\n"
    "TYPESAFE_API_KEY=ts-" + "y" * 30 + "\nTICO_TOPIC_FRESH=48\nTICO_SUPPORT_ACCESS=on\n"
    "TICO_MIGRATE_TO_AUTOMATIONS=1\nTICO_OIDC_ALLOWED_DOMAINS=tico.team\n"
    # the cell's own, or a single-company install's: never kept
    "TICO_DOMAIN=old.example.com\nTICO_OIDC_LABEL=Google\nTICO_TAG=v0.0.1\nTICO_PORT=8765\nCOMPOSE_PROFILES=caddy\n"
    "CLOUDFLARE_TUNNEL_TOKEN=" + "c" * 40 + "\nTICO_CADDY_VISUALS=1\nTICO_TUNNEL_X=1\n"
    "TICO_EXPECTED_AWS_ACCOUNT=123456789012\nTICO_OWNER_LINK_HASH=" + "0" * 64 + "\n"
)
IGNORED = [
    "CLOUDFLARE_TUNNEL_TOKEN",
    "COMPOSE_PROFILES",
    "TICO_CADDY_VISUALS",
    "TICO_DOMAIN",
    "TICO_EXPECTED_AWS_ACCOUNT",
    "TICO_OIDC_LABEL",
    "TICO_OWNER_LINK_HASH",
    "TICO_PORT",
    "TICO_TAG",
    "TICO_TUNNEL_X",
]


def test_carried_settings_are_kept_and_the_cells_own_win(ready):
    answer = ready(*move_args(ready, "--env-file", secret_file(ready.tmp, "old.env", CARRIED)))
    assert answer["ok"] and answer["ignored"] == IGNORED and answer["unused"] == ["TICO_MIGRATE_TO_AUTOMATIONS"]
    assert "k" * 30 not in json.dumps(answer) and "123456789012" not in json.dumps(answer)
    d = ready.root / "companies" / "ticoteam"
    assert stat.S_IMODE((d / "extra.env").stat().st_mode) == 0o600
    extra = envfile.parse((d / "extra.env").read_text())
    assert set(extra).isdisjoint(IGNORED) and extra["TICO_RUNNER_URL"] == "https://runner.tico.team"
    env = envfile.parse((d / ".env").read_text())
    assert env["TICO_RUNNER_URL"] == "https://runner.tico.team" and env["TICO_BLOB_BUCKET"] == "tico-team-blobs"
    assert env["TYPESAFE_API_KEY"] == "ts-" + "y" * 30 and env["TICO_OIDC_ALLOWED_DOMAINS"] == "tico.team"
    assert env["TICO_DOMAIN"] == "hub.tico.team" and env["TICO_OIDC_LABEL"] == "Tico account"
    assert env["TICO_TAG"] == "v1.2.3" and env["TICO_PORT"] == "20000" and env["TICO_OWNER_LINK_HASH"] != "0" * 64
    for key in ("COMPOSE_PROFILES", "CLOUDFLARE_TUNNEL_TOKEN", "TICO_CADDY_VISUALS", "TICO_EXPECTED_AWS_ACCOUNT"):
        assert key not in env
    # Left out again: kept, nothing changes. Then `update` keeps them too.
    files = {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}
    again = ready(*move_args(ready))
    assert again["changed"] is False and "ignored" not in again
    assert {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()} == files
    assert ready("update", "--company", "ticoteam", "--version", "v1.3.0")["ok"]
    env = envfile.parse((d / ".env").read_text())
    assert env["TICO_TAG"] == "v1.3.0" and env["TICO_BLOB_REGION"] == "us-west-2" and env["TICO_TOPIC_FRESH"] == "48"


def test_a_new_env_file_replaces_the_carried_settings(ready):
    ready(*move_args(ready, "--env-file", secret_file(ready.tmp, "old.env", CARRIED)))
    assert "visual_host" not in record(ready, "ticoteam") and "ticoteam-visuals" not in caddyfile(ready)
    answer = ready(*move_args(ready, "--env-file", secret_file(ready.tmp, "new.env", "TICO_TOPIC_FRESH=24")))
    assert answer["changed"] is True and answer["ignored"] == []
    env = envfile.parse((ready.root / "companies" / "ticoteam" / ".env").read_text())
    assert env["TICO_TOPIC_FRESH"] == "24" and "TICO_BLOB_BUCKET" not in env and "TICO_RUNNER_URL" not in env
    # Carried to default: the company gains its visuals host; default to carried: it loses it again.
    assert record(ready, "ticoteam")["visual_host"] == "ticoteam-visuals.tico.team"
    assert env["TICO_VISUAL_ORIGIN"] == "https://ticoteam-visuals.tico.team" and "ticoteam-visuals" in caddyfile(ready)
    ready(*move_args(ready, "--env-file", secret_file(ready.tmp, "back.env", CARRIED)))
    assert "visual_host" not in record(ready, "ticoteam") and "ticoteam-visuals" not in caddyfile(ready)
    assert env_of(ready, "ticoteam")["TICO_VISUAL_ORIGIN"] == "https://hub.ticofiles.com"


@pytest.mark.parametrize(
    "text", ["lower_case=1", "TICO_X", "1TICO=1", "TICO X=1", "TICO_X=a\x07b", "K" + "X" * 64 + "=1"]
)
def test_bad_env_files_are_refused_without_their_values(ready, text):
    answer = ready(*move_args(ready, "--env-file", secret_file(ready.tmp, "bad.env", "TICO_OK=1\n" + text)))
    assert answer["error"] == "secret_file" and "--env-file" in answer["detail"] and "a\x07b" not in answer["detail"]
    assert not (ready.root / "companies" / "ticoteam").exists()


def test_an_env_file_others_can_read_is_refused(ready):
    answer = ready(*move_args(ready, "--env-file", secret_file(ready.tmp, "loose.env", "TICO_STALE_REVIEW=1", 0o644)))
    assert answer["error"] == "secret_file"


def test_carried_values_are_scrubbed_from_answers(ready):
    ready(*move_args(ready, "--env-file", secret_file(ready.tmp, "old.env", CARRIED)))
    ready.system.health["hub.tico.team"] = 503
    ready.system.fail["logs"] = Result(0, "server: bad TYPESAFE_API_KEY=ts-" + "y" * 30 + "\n")
    answer = ready("update", "--company", "ticoteam", "--version", "v1.3.0", "--timeout", "1")
    assert answer["ok"] is False and "y" * 30 not in json.dumps(answer) and "********" in answer["detail"]


# importing its data

import tarfile  # noqa: E402


def data_tar(tmp_path, name="data.tar.gz", extra=None, mode=0o600, hub=True):
    """An install's /data as `tar -C /data -czf ... .` makes it, plus `extra` (TarInfo, bytes) members."""
    import io as _io

    path = tmp_path / name
    files = {
        "hub.sqlite": b"db",
        "hub.sqlite-wal": b"wal",
        "credential.key": b"k" * 32,
        "github-app.key": b"pem",
        "tico-session-secret": b"s",
        "visual-secret": b"v",
        "registry/bots/a.yaml": b"name: a\n",
        "blobs/ab/abcdef": b"x" * 100,
    }
    if not hub:
        files.pop("hub.sqlite")
    with tarfile.open(path, "w:gz" if name.endswith("gz") else "w") as tar:
        root = tarfile.TarInfo("./")
        root.type, root.mode = tarfile.DIRTYPE, 0o755
        tar.addfile(root)
        for dname in ("registry", "registry/bots", "blobs", "blobs/ab"):
            info = tarfile.TarInfo(f"./{dname}")
            info.type, info.mode = tarfile.DIRTYPE, 0o755
            tar.addfile(info)
        for fname, body in files.items():
            info = tarfile.TarInfo(f"./{fname}")
            info.size, info.mode, info.uid = len(body), 0o600, 10001
            tar.addfile(info, _io.BytesIO(body))
        for info, body in extra or []:
            tar.addfile(info, _io.BytesIO(body) if body is not None else None)
    os.chmod(path, mode)
    return str(path), sum(len(b) for b in files.values())


def member(name, kind=tarfile.REGTYPE, linkname="", body=b""):
    info = tarfile.TarInfo(name)
    info.type, info.linkname, info.size = kind, linkname, len(body) if kind == tarfile.REGTYPE else 0
    return info, (body if kind == tarfile.REGTYPE else None)


def test_import_fills_a_new_companys_data_before_its_first_start(ready):
    archive, size = data_tar(ready.tmp, extra=[member("./registry/b.yaml", tarfile.LNKTYPE, "./registry/bots/a.yaml")])
    d = ready.root / "companies" / "ticoteam"
    seen, real = [], ready.system.run

    def run(argv, **kw):
        if "up" in argv and "--project-name" in argv:
            seen.append((d / "data" / "hub.sqlite").read_bytes())
        return real(argv, **kw)

    ready.system.run = run
    answer = ready(*move_args(ready, "--import-data", archive))
    assert answer["ok"] and answer["imported"] is True and answer["imported_bytes"] == size and answer["changed"]
    assert seen == [b"db"]  # in place before the server first started
    assert (d / "data" / "registry" / "bots" / "a.yaml").read_text() == "name: a\n"
    assert (d / "data" / "registry" / "b.yaml").read_text() == "name: a\n"
    assert not (d / cell.IMPORT_STAGING).exists() and stat.S_IMODE((d / "data").stat().st_mode) == 0o700
    # Owned while still in the staging folder: the rename keeps the owner.
    owned = {p.replace(cell.IMPORT_STAGING, "data") for p, uid, gid in ready.system.chowns if uid == gid == 10001}
    for p in (d / "data").rglob("*"):
        assert str(p) in owned
    assert str(d / "data") in owned
    # Imported once: the same command again is refused and touches nothing; without it the company converges.
    assert ready(*move_args(ready, "--import-data", archive))["error"] == "data_exists"
    assert ready(*move_args(ready))["changed"] is False


def test_a_plain_tar_imports_too(ready):
    archive, size = data_tar(ready.tmp, name="data.tar")
    assert ready(*move_args(ready, "--import-data", archive))["imported_bytes"] == size


def test_import_refuses_a_company_that_has_data(ready):
    ready(*add_args(ready, "boatyard"))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("live db")
    archive, _ = data_tar(ready.tmp)
    assert ready(*add_args(ready, "boatyard", "--import-data", archive))["error"] == "data_exists"
    assert (d / "data" / "hub.sqlite").read_text() == "live db" and not (d / cell.IMPORT_STAGING).exists()


def test_import_into_a_kept_but_empty_data_folder(ready):
    ready(*add_args(ready, "boatyard"))
    ready("remove", "--company", "boatyard", "--keep-data")
    archive, _ = data_tar(ready.tmp)
    answer = ready(*add_args(ready, "boatyard", "--import-data", archive))
    assert answer["imported"] is True
    assert (ready.root / "companies" / "boatyard" / "data" / "hub.sqlite").read_bytes() == b"db"


@pytest.mark.parametrize(
    "bad",
    [
        member("/etc/cron.d/x", body=b"x"),
        member("./../escape", body=b"x"),
        member("./a/../../escape", body=b"x"),
        member("./link", tarfile.SYMTYPE, "../../etc/passwd"),
        member("./link", tarfile.SYMTYPE, "hub.sqlite"),
        member("./hard", tarfile.LNKTYPE, "/etc/passwd"),
        member("./hard", tarfile.LNKTYPE, "../outside"),
        member("./hard", tarfile.LNKTYPE, "./not-in-the-archive"),
        member("./tty", tarfile.CHRTYPE),
        member("./disk", tarfile.BLKTYPE),
        member("./pipe", tarfile.FIFOTYPE),
    ],
)
def test_a_bad_archive_is_refused_whole_and_leaves_nothing(ready, bad):
    archive, _ = data_tar(ready.tmp, extra=[bad])
    answer = ready(*move_args(ready, "--import-data", archive))
    assert answer["error"] == "bad_archive"
    assert not (ready.root / "companies" / "ticoteam").exists()
    assert not (ready.tmp / "escape").exists() and not (ready.root / "companies" / "escape").exists()


def test_an_archive_of_the_folder_not_its_contents_is_refused(ready):
    archive, _ = data_tar(ready.tmp, hub=False, extra=[member("./data/hub.sqlite", body=b"db")])
    assert ready(*move_args(ready, "--import-data", archive))["error"] == "bad_archive"


def test_not_an_archive_or_not_private(ready):
    junk = ready.tmp / "junk.tar.gz"
    junk.write_bytes(b"not a tar at all" * 100)
    os.chmod(junk, 0o600)
    assert ready(*move_args(ready, "--import-data", str(junk)))["error"] == "bad_archive"
    loose, _ = data_tar(ready.tmp, name="loose.tar.gz", mode=0o644)
    assert ready(*move_args(ready, "--import-data", loose))["error"] == "secret_file"
    link = ready.tmp / "link.tar.gz"
    link.symlink_to(data_tar(ready.tmp)[0])
    assert ready(*move_args(ready, "--import-data", str(link)))["error"] == "bad_archive"
    assert ready(*move_args(ready, "--import-data", str(ready.tmp / "missing.tar")))["error"] == "bad_archive"
    assert not (ready.root / "companies" / "ticoteam").exists()


def test_an_import_whose_add_fails_later_leaves_nothing(ready):
    ready(*add_args(ready, "boatyard"))
    archive, _ = data_tar(ready.tmp)
    answer = ready(*move_args(ready, "--alias", "boatyard.tico.team", "--import-data", archive))
    assert answer["error"] == "domain_taken"
    assert not (ready.root / "companies" / "ticoteam").exists()


def test_a_whole_move_is_idempotent(tunneled):
    archive, _ = data_tar(tunneled.tmp)
    env_file = secret_file(tunneled.tmp, "old.env", CARRIED)
    aliases = ["--alias", "runner.tico.team", "--alias", "hub.ticofiles.com"]
    first = tunneled(
        *move_args(
            tunneled,
            *aliases,
            "--env-file",
            env_file,
            "--import-data",
            archive,
            "--company-name",
            "Tico Team",
            "--signin-label",
            "Google",
        )
    )
    assert first["ok"] and first["imported"] is True
    d = tunneled.root / "companies" / "ticoteam"
    files = {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()}
    n = len(tunneled.system.calls)
    second = tunneled(
        *move_args(
            tunneled, *aliases, "--env-file", env_file, "--company-name", "Tico Team", "--signin-label", "Google"
        )
    )
    assert second["changed"] is False and second["ignored"] == first["ignored"]
    assert {p.name: p.read_bytes() for p in d.iterdir() if p.is_file()} == files
    assert restarts(tunneled, n) == 0
    env = envfile.parse((d / ".env").read_text())
    assert env["TICO_TEAM_NAME"] == "Tico Team" and env["TICO_OIDC_LABEL"] == "Google"


# --- each company's updater (setup/cell_updater.py) -------------------------------------------------------------

from setup import cell_updater as U  # noqa: E402
from setup.tests.helpers.cell import FakeSystem, ROOT, SECRET, add_args, host, ready, record, secret_file, utc_in
from setup.tests.helpers.cell import KMS_ARN, KMS_KEY_ID, KMS_SECRET, kms_args

UPDATER_SOURCE = ROOT / "docker" / "updater.py"


def service(host, core="v9.0.0", **kw):
    def never(*a):
        pytest.fail("a core was fetched or run")

    kw = {"cores": host.tmp / "cores", "fetch": never, "run_core": never, **kw}
    return U.Service(
        host.root,
        host.system,
        core=lambda: core,
        **kw,
        make_cell=lambda: cell.Cell(host.root, host.system, host.etc, ROOT / "compose.yaml"),
    )


def token(host, slug="boatyard"):
    return (host.root / "companies" / slug / "control" / cell.TOKEN_NAME).read_text().strip()


def peer(index=0):
    return f"10.208.{index}.5"  # a container on company `index`'s default network


def ask(svc, slug="boatyard", body=None, index=0, auth=None, method="POST", path="/update"):
    """A request as Handler passes it on: the gate, then the route; then waits for any update it started."""
    if auth is None:
        auth = "Bearer " + svc.token(slug)
    refused = svc.gate(slug, index, peer(index), auth)
    if refused:
        return refused
    answer = (
        svc.get(slug, path)
        if method == "GET"
        else svc.post(slug, index, path, json.dumps(body if body is not None else {"version": "v1.3.0"}).encode())
    )
    for worker in list(svc.workers):
        worker.join(10)
    return answer


def status(svc, slug="boatyard"):
    return svc.get(slug, "/status")[1]


def test_each_company_has_its_own_updater_token_only_its_server_reads(ready):
    ready(*add_args(ready, "alpha"))
    ready(*add_args(ready, "bravo"))
    a, b = token(ready, "alpha"), token(ready, "bravo")
    assert a != b and len(a) >= 32
    for slug in ("alpha", "bravo"):
        path = ready.root / "companies" / slug / "control" / cell.TOKEN_NAME
        assert stat.S_IMODE(path.stat().st_mode) == 0o600 and (str(path), 10001, 10001) in ready.system.chowns
    assert ready(*add_args(ready, "alpha"))["changed"] is False and token(ready, "alpha") == a  # kept, once made
    assert a not in ready.system.argv_text() and a not in json.dumps(ready("status", "--company", "alpha"))
    env = envfile.parse((ready.root / "companies" / "bravo" / ".env").read_text())
    assert env["TICO_UPDATER_URL"] == "http://10.208.1.1:8090"  # bravo's own network, not alpha's


def test_a_companys_updater_answers_only_that_company(ready):
    ready(*add_args(ready, "alpha"))
    ready(*add_args(ready, "bravo"))
    svc = service(ready)
    mine, theirs = "Bearer " + token(ready, "alpha"), "Bearer " + token(ready, "bravo")
    assert svc.gate("alpha", 0, peer(0), mine) is None
    assert svc.gate("alpha", 0, peer(0), theirs) == (401, {"error": "unauthorized"})  # bravo's token at alpha's
    assert svc.gate("alpha", 0, peer(1), mine)[0] == 403  # bravo's container, even holding alpha's token
    assert svc.gate("alpha", 0, "127.0.0.1", mine)[0] == 403
    assert svc.gate("alpha", 1, peer(1), mine)[0] == 403  # a listener whose slot is no longer alpha's
    ready("remove", "--company", "alpha", "--keep-data")
    assert svc.gate("alpha", 0, peer(0), mine)[0] == 403


@pytest.mark.parametrize("auth", ["", "Bearer", "Bearer ", "Bearer wrong", "Basic abc"])
def test_a_missing_or_wrong_token_is_refused(ready, auth):
    ready(*add_args(ready))
    svc = service(ready)
    assert ask(svc, auth=auth) == (401, {"error": "unauthorized"})
    assert ready.system.images == {f"{cell.SERVER_IMAGE}:v1.2.3"}  # nothing pulled


@pytest.mark.parametrize("bad", ["missing", "empty", "short", "symlink"])
def test_no_usable_token_file_refuses_every_request(ready, bad):
    ready(*add_args(ready))
    svc = service(ready)
    path = ready.root / "companies" / "boatyard" / "control" / cell.TOKEN_NAME
    old = path.read_text().strip()
    path.unlink()
    if bad == "empty":
        path.write_text("")
    elif bad == "short":
        path.write_text("abc\n")
    elif bad == "symlink":  # the server owns the folder: a link to a file it can guess is no token
        (ready.tmp / "guessable").write_text(old + "\n")
        path.symlink_to(ready.tmp / "guessable")
    assert svc.token("boatyard") == ""
    for auth in ("Bearer ", "Bearer " + old, "Bearer abc"):
        assert svc.gate("boatyard", 0, peer(0), auth) == (401, {"error": "unauthorized"})


def test_the_body_never_chooses_the_company(ready):
    ready(*add_args(ready, "alpha"))
    ready(*add_args(ready, "bravo"))
    svc = service(ready)
    code, _ = ask(svc, "alpha", {"version": "v1.3.0", "company": "bravo", "slug": "bravo", "from": "1.2.3"})
    assert code == 202 and status(svc, "alpha")["state"] == "healthy"
    assert record(ready, "alpha")["version"] == "v1.3.0" and record(ready, "bravo")["version"] == "v1.2.3"
    assert status(svc, "bravo")["state"] == "idle"


@pytest.mark.parametrize(
    "version", ["1.3.0-rc.1", "v1.3", "1.3.0.1", "nightly", "", "../../etc", 130, None, "v1.3.0\n", "LATEST"]
)
def test_only_a_stable_release_or_latest_is_accepted(ready, version):
    ready(*add_args(ready))
    svc = service(ready)
    assert ask(svc, body={"version": version}) == (422, {"error": "version is latest or X.Y.Z"})
    assert ask(svc, body=["v1.3.0"])[0] == 422 and status(svc)["state"] == "idle"


def test_latest_is_the_newest_published_release(ready):
    ready(*add_args(ready))
    svc = service(ready)
    ready.system.release = "v1.4.2"
    assert ask(svc, body={"version": "latest", "from": "1.2.3"})[0] == 202
    assert status(svc)["state"] == "healthy" and record(ready)["version"] == "v1.4.2"


@pytest.mark.parametrize("case", ["unpublished", "github down", "unpublished, newer than the core"])
def test_a_release_it_may_not_run_changes_nothing(ready, case):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    before, n = (d / ".env").read_text(), len(ready.system.calls)
    if case.startswith("unpublished"):
        ready.system.unpublished.add("v1.3.0")
    elif case == "github down":
        ready.system.unpublished = None
    svc = service(ready, core="v1.2.9" if "newer" in case else "v9.0.0")  # no core fetched for an unpublished tag
    assert ask(svc)[0] == 202
    s = status(svc)
    assert s["state"] == "failed" and s["message"].startswith("Not updated: ")
    assert ("could not check" if case == "github down" else "not a published release") in s["message"]
    assert (d / ".env").read_text() == before and record(ready)["version"] == "v1.2.3"
    assert not any("pull" in c or "stop" in c for c in ready.system.calls[n:])
    assert len(svc.diagnostics("boatyard")["errors"]) == 1


def test_an_older_release_is_refused_as_the_sidecar_refuses_it(ready):
    ready(*add_args(ready))
    svc = service(ready)
    assert ask(svc, body={"version": "1.2.2"}) == (409, {"error": "older than the running version"})
    assert ask(svc, body={"version": "1.2.3"})[0] == 202 and status(svc)["state"] == "healthy"  # the same is fine


def test_a_second_request_while_one_runs_gets_409(ready):
    ready(*add_args(ready))
    svc = service(ready)
    release, real = __import__("threading").Event(), ready.system.run

    def run(argv, **kw):
        if argv[:2] == ["docker", "pull"]:
            release.wait(10)
        return real(argv, **kw)

    ready.system.run = run
    auth = "Bearer " + token(ready)
    assert svc.post("boatyard", 0, "/update", b'{"version": "v1.3.0"}')[0] == 202
    code, body = svc.post("boatyard", 0, "/update", b'{"version": "v1.4.0"}')
    assert code == 409 and body["error"] == "an update is already running" and body["to"] == "v1.3.0"
    assert svc.gate("boatyard", 0, peer(0), auth) is None and status(svc)["state"] == "pulling"
    release.set()
    for worker in list(svc.workers):
        worker.join(10)
    assert status(svc)["state"] == "healthy" and record(ready)["version"] == "v1.3.0"


def test_staff_holding_the_company_gets_its_request_a_409(ready):
    ready(*add_args(ready))
    svc = service(ready)
    fd = os.open(ready.root / "locks" / "company-boatyard.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # `cell update` (or add, stop...) run by staff, under way
    try:
        code, body = ask(svc)
        assert code == 409 and "Another cell command" in body["message"] and status(svc)["state"] == "idle"
    finally:
        os.close(fd)
    assert ask(svc)[0] == 202 and status(svc)["state"] == "healthy"


def test_a_sleep_request_sleeps_the_company_with_its_wake_at(ready):
    ready(*add_args(ready))
    svc = service(ready, lead=0)
    at = utc_in(2 * 86400)
    assert ask(svc, path="/sleep", body={"wake_at": at, "reason": "idle"}) == (
        202,
        {"state": "sleeping", "wake_at": at},
    )
    assert record(ready)["state"] == "sleeping" and record(ready)["wake_at"] == at
    assert ready.system.ps["boatyard"][0] == "exited" and "reverse_proxy 127.0.0.1:8082" in caddyfile(ready)


@pytest.mark.parametrize("body", [{"wake_at": None}, {}])
def test_a_sleep_without_a_time_is_an_ordinary_sleep(ready, body):
    ready(*add_args(ready))
    svc = service(ready, lead=0)
    assert ask(svc, path="/sleep", body=body) == (202, {"state": "sleeping", "wake_at": None})
    assert record(ready)["state"] == "sleeping" and "wake_at" not in record(ready)
    assert "reverse_proxy 127.0.0.1:8082" in caddyfile(ready)


def test_a_sleep_body_never_chooses_the_company(ready):
    ready(*add_args(ready, "alpha"))
    ready(*add_args(ready, "bravo"))
    svc = service(ready, lead=0)
    body = {"wake_at": None, "company": "bravo", "slug": "bravo", "reason": "idle"}
    assert ask(svc, "alpha", path="/sleep", body=body) == (202, {"state": "sleeping", "wake_at": None})
    assert record(ready, "alpha")["state"] == "sleeping" and record(ready, "bravo")["state"] == "running"


@pytest.mark.parametrize(
    "wake_at", ["2026-10-30 18:00:00Z", "tomorrow", "2026-10-30T18:00:00", 12345, "2099-01-01T00:00:00Z"]
)
def test_a_bad_wake_at_is_422_and_changes_nothing(ready, wake_at):
    ready(*add_args(ready))
    svc = service(ready, lead=0)
    assert ask(svc, path="/sleep", body={"wake_at": wake_at}) == (422, {"error": "bad_wake_at"})
    assert record(ready)["state"] == "running" and ready.system.ps["boatyard"][0] == "running"


@pytest.mark.parametrize("body", [b"not json", b"[]", b'"x"'])
def test_a_body_that_is_not_a_json_object_is_422(ready, body):
    ready(*add_args(ready))
    svc = service(ready, lead=0)
    assert svc.post("boatyard", 0, "/sleep", body) == (422, {"error": "bad_body"})
    assert record(ready)["state"] == "running"


def test_a_sleep_while_an_update_runs_or_staff_hold_the_company_is_busy(ready):
    ready(*add_args(ready))
    svc = service(ready, lead=0)
    svc.set("boatyard", state="pulling")
    assert ask(svc, path="/sleep", body={"wake_at": None}) == (409, {"error": "busy"})
    svc.set("boatyard", state="idle")
    fd = os.open(ready.root / "locks" / "company-boatyard.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # `cell update` (or stop, start...) run by staff, under way
    try:
        assert ask(svc, path="/sleep", body={"wake_at": None}) == (409, {"error": "busy"})
    finally:
        os.close(fd)
    assert record(ready)["state"] == "running" and status(svc)["state"] == "idle"
    assert ask(svc, path="/sleep", body={"wake_at": None})[0] == 202 and record(ready)["state"] == "sleeping"


def held_sleep(svc):
    """The service with each sleep's work held before its lead ends: (release, the sleep threads started so far)."""
    import threading

    lead, real = threading.Event(), svc.sleep_work
    svc.sleep_work = lambda slug, mine: (lead.wait(10), real(slug, mine))
    return lead, lambda: [w for w in list(svc.workers) if w.name.startswith("sleep-")]


def test_an_update_admitted_during_a_sleeps_lead_cancels_the_sleep(ready):
    import threading

    ready(*add_args(ready))
    svc = service(ready, lead=0)
    lead, sleepers = held_sleep(svc)
    checked, real = threading.Event(), ready.system.release_published
    ready.system.release_published = lambda tag: checked.wait(10) and real(tag)  # the update held at its check
    assert svc.post("boatyard", 0, "/sleep", b'{"wake_at": null}') == (202, {"state": "sleeping", "wake_at": None})
    held = sleepers()
    assert svc.post("boatyard", 0, "/update", b'{"version": "v1.3.0"}')[0] == 202 and svc.sleeps == {}
    lead.set()  # the sleep's lead ends while the update is under way
    for worker in held:
        worker.join(10)
    assert record(ready)["state"] == "running" and ready.system.ps["boatyard"][0] == "running"
    assert status(svc)["state"] == "pulling" and svc.sleeps == {}
    checked.set()
    for worker in list(svc.workers):
        worker.join(10)
    assert status(svc)["state"] == "healthy" and record(ready)["version"] == "v1.3.0"
    assert record(ready)["state"] == "running" and ready.system.ps["boatyard"][0] == "running"


def test_an_update_while_a_sleep_stops_the_server_is_refused_until_it_is_done(ready):
    import threading

    ready(*add_args(ready))
    svc = service(ready, lead=0)
    stopping, go, real = threading.Event(), threading.Event(), ready.system.run

    def run(argv, **kw):
        if "--project-name" in argv and "stop" in argv:
            stopping.set()
            go.wait(10)
        return real(argv, **kw)

    ready.system.run = run
    assert svc.post("boatyard", 0, "/sleep", b'{"wake_at": null}')[0] == 202
    assert stopping.wait(10)  # committed: the server is stopping
    code, body = svc.post("boatyard", 0, "/update", b'{"version": "v1.3.0"}')
    assert code == 409 and "going to sleep" in body["message"] and status(svc)["state"] == "idle"
    assert svc.post("boatyard", 0, "/sleep", b'{"wake_at": null}') == (409, {"error": "busy"})
    go.set()
    for worker in list(svc.workers):
        worker.join(10)
    assert record(ready)["state"] == "sleeping" and svc.sleeps == {}
    assert ask(svc)[0] == 202 and status(svc)["state"] == "healthy"  # the reservation is gone: updated, still asleep
    assert record(ready)["version"] == "v1.3.0" and record(ready)["state"] == "sleeping"


def test_a_later_sleep_replaces_a_pending_one_and_its_wake_at_wins(ready):
    ready(*add_args(ready))
    svc = service(ready, lead=0)
    lead, sleepers = held_sleep(svc)
    first, second = utc_in(86400), utc_in(2 * 86400)
    assert svc.post("boatyard", 0, "/sleep", json.dumps({"wake_at": first}).encode())[0] == 202
    assert svc.post("boatyard", 0, "/sleep", json.dumps({"wake_at": second}).encode())[0] == 202
    held = sleepers()
    lead.set()
    for worker in held:
        worker.join(10)
    assert record(ready)["state"] == "sleeping" and record(ready)["wake_at"] == second and svc.sleeps == {}
    assert sum(1 for c in ready.system.calls if "--project-name" in c and "stop" in c) == 1


def test_a_sleep_that_fails_releases_its_reservation(ready):
    ready(*add_args(ready))
    svc = service(ready, lead=0)
    ready.system.fail["stop server"] = Result(1, "", "cannot stop")
    assert ask(svc, path="/sleep", body={"wake_at": None})[0] == 202
    assert record(ready)["state"] == "running" and svc.sleeps == {}
    ready.system.fail.clear()
    assert ask(svc)[0] == 202 and status(svc)["state"] == "healthy"


def test_sleep_over_http_is_gated_and_sized_as_update_is(ready):
    import http.client

    ready(*add_args(ready))
    svc = service(ready, lead=0, bind=lambda index: ("127.0.0.1", 0), subnet=lambda index: "127.0.0.0/8")
    listener = U.Listener(svc, "boatyard", 0, svc.bind(0))
    try:
        port = listener.server_address[1]

        def call(body, auth="Bearer " + token(ready)):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("POST", "/sleep", body=body, headers={"Authorization": auth})
            r = c.getresponse()
            out = (r.status, json.loads(r.read()))
            c.close()
            return out

        assert call(b'{"wake_at": null}', auth="Bearer nope") == (401, {"error": "unauthorized"})
        assert call(b"x" * (U.MAX_BODY + 1))[0] == 413
        assert call(b'{"wake_at": "soon"}') == (422, {"error": "bad_wake_at"})
        assert call(b'{"wake_at": null}') == (202, {"state": "sleeping", "wake_at": None})
        for worker in list(svc.workers):
            worker.join(10)
        assert record(ready)["state"] == "sleeping"
    finally:
        listener.shutdown()
        listener.server_close()
    strict = service(ready, lead=0, bind=lambda index: ("127.0.0.1", 0))  # the real subnet: loopback is not boatyard
    listener = U.Listener(strict, "boatyard", 0, strict.bind(0))
    try:
        c = http.client.HTTPConnection("127.0.0.1", listener.server_address[1], timeout=5)
        c.request("POST", "/sleep", body=b'{"wake_at": null}', headers={"Authorization": "Bearer " + token(ready)})
        assert c.getresponse().status == 403
        c.close()
    finally:
        listener.shutdown()
        listener.server_close()


def test_get_sleep_answers_the_company_policy(ready):
    ready(*add_args(ready, "boatyard"))
    ready(*add_args(ready, "alpha"))
    svc = service(ready)
    assert ask(svc, path="/sleep", method="GET") == (200, {"minutes": None})  # no policy yet
    ready("set-sleep", "--company", "boatyard", "--minutes", "30")
    assert ask(svc, path="/sleep", method="GET") == (200, {"minutes": 30})
    ready("set-sleep", "--company", "boatyard", "--minutes", "0")
    assert ask(svc, path="/sleep", method="GET") == (200, {"minutes": 0})  # never sleeps
    ready("set-sleep", "--company", "boatyard", "--minutes", "default")
    assert ask(svc, path="/sleep", method="GET") == (200, {"minutes": None})
    ready("set-sleep", "--company", "alpha", "--minutes", "1440")
    assert ask(svc, "alpha", index=1, path="/sleep", method="GET") == (200, {"minutes": 1440})
    assert ask(svc, path="/sleep", method="GET") == (200, {"minutes": None})  # its own record only


@pytest.mark.parametrize("value", [5000, -1, "30", True, None])
def test_get_sleep_answers_null_for_a_record_that_holds_no_valid_policy(ready, value):
    ready(*add_args(ready))
    path = ready.root / "companies" / "boatyard" / "company.json"
    c = json.loads(path.read_text())
    c["sleep_minutes"] = value
    path.write_text(json.dumps(c))
    assert status_of(service(ready), "/sleep") == {"minutes": None}


def status_of(svc, path):
    return svc.get("boatyard", path)[1]


def test_get_sleep_over_http_is_gated_as_status_is(ready):
    import http.client

    ready(*add_args(ready))
    ready("set-sleep", "--company", "boatyard", "--minutes", "30")
    svc = service(ready, bind=lambda index: ("127.0.0.1", 0), subnet=lambda index: "127.0.0.0/8")
    listener = U.Listener(svc, "boatyard", 0, svc.bind(0))
    try:

        def call(auth):
            c = http.client.HTTPConnection("127.0.0.1", listener.server_address[1], timeout=5)
            c.request("GET", "/sleep", headers={"Authorization": auth})
            r = c.getresponse()
            out = (r.status, json.loads(r.read()))
            c.close()
            return out

        assert call("Bearer nope") == (401, {"error": "unauthorized"})
        assert call("Bearer " + token(ready)) == (200, {"minutes": 30})
    finally:
        listener.shutdown()
        listener.server_close()
    strict = service(ready, bind=lambda index: ("127.0.0.1", 0))  # the real subnet: loopback is not boatyard
    listener = U.Listener(strict, "boatyard", 0, strict.bind(0))
    try:
        c = http.client.HTTPConnection("127.0.0.1", listener.server_address[1], timeout=5)
        c.request("GET", "/sleep", headers={"Authorization": "Bearer " + token(ready)})
        assert c.getresponse().status == 403
        c.close()
    finally:
        listener.shutdown()
        listener.server_close()


def load_sidecar(monkeypatch, tmp_path):
    import importlib.util

    for key, value in {
        "TICO_UPDATER_MODE": "",
        "TICO_PROJECT_DIR": str(tmp_path),
        "TICO_UPDATER_SELF": "never",
        "TICO_UPDATER_TOKEN_FILE": str(tmp_path / "token"),
        "TICO_UPDATER_BUNDLE": "never",
    }.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location("tico_updater_for_cell", UPDATER_SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_status_and_diagnostics_have_the_sidecars_shape(ready, monkeypatch):
    sidecar = load_sidecar(monkeypatch, ready.tmp / "sidecar")
    ready(*add_args(ready))
    svc = service(ready)
    assert set(status(svc)) == set(sidecar.status)  # idle, before any update
    code, accepted = svc.post("boatyard", 0, "/update", b'{"version": "1.3.0", "from": "1.2.3"}')
    for worker in list(svc.workers):
        worker.join(10)
    assert (
        code == 202 and accepted["state"] == "pulling" and accepted["to"] == "v1.3.0" and accepted["from"] == "v1.2.3"
    )
    sidecar.status.update(state="pulling", to="v1.3.0", message="", snapshot="", restored=False, **{"from": "v1.2.3"})
    assert set(accepted) == set(sidecar.status)
    monkeypatch.setattr(sidecar, "compose", lambda *a, **k: "c1\n")
    monkeypatch.setattr(
        sidecar.subprocess,
        "run",
        lambda argv, **k: subprocess.CompletedProcess(
            argv, 0, "server|running|healthy|0" if "inspect" in argv else "27.0", ""
        ),
    )
    theirs = sidecar.diagnostics()
    ready.system.fail["ps -a -q"] = Result(0, "c1\n")
    ready.system.fail["docker inspect"] = Result(0, "server|running|healthy|2\n")
    ours = svc.diagnostics("boatyard")
    assert set(ours) == set(theirs) | {"note"} and ours["mode"] == "cell" and ours["version"] == "v9.0.0"
    assert ours["note"] == ""  # the company runs a release this core has
    assert ours["containers"] == [{"name": "server", "state": "running", "health": "healthy", "restarts": 2}]
    assert set(ours["containers"][0]) == set(theirs["containers"][0])
    # Only this company's project is asked about.
    assert any("--project-name tico-boatyard" in " ".join(c) and "ps" in c for c in ready.system.calls)


def test_an_update_through_it_is_cell_update_with_its_snapshot(ready):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    svc = service(ready)
    assert ask(svc, body={"version": "1.3.0", "from": "1.2.3"})[0] == 202
    s = status(svc)
    assert (s["state"], s["from"], s["to"], s["restored"]) == ("healthy", "v1.2.3", "v1.3.0", False)
    assert s["snapshot"] and (d / "snapshots" / s["snapshot"] / "hub.sqlite").read_text() == "db v1"
    assert envfile.parse((d / ".env").read_text())["TICO_TAG"] == "v1.3.0" and "pending" not in record(ready)
    # The outcome survives the service being restarted (`cell init` from another core folder).
    assert status(service(ready)) == s
    assert json.loads((d / U.STATUS_FILE).read_text())["state"] == "healthy"
    assert stat.S_IMODE((d / U.STATUS_FILE).stat().st_mode) == 0o600


def test_a_release_that_does_not_come_up_is_rolled_back_with_its_database(ready):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    migrate_then_fail(ready)
    svc = service(ready)
    real = cell.HEALTH_TIMEOUT
    cell.HEALTH_TIMEOUT = 1
    try:
        assert ask(svc, body={"version": "v2.0.0"})[0] == 202
    finally:
        cell.HEALTH_TIMEOUT = real
    s = status(svc)
    assert s["state"] == "rolled_back" and s["restored"] is True and "did not come up" in s["message"]
    assert "back on v1.2.3" in s["message"] and (d / "data" / "hub.sqlite").read_text() == "db v1"
    assert record(ready)["version"] == "v1.2.3" and svc.diagnostics("boatyard")["errors"][0].endswith(
        s["message"][:250]
    )


def test_an_update_left_running_by_a_stopped_service_says_so(ready):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / U.STATUS_FILE).write_text(json.dumps({"state": "restarting", "from": "v1.2.3", "to": "v1.3.0", "message": ""}))
    s = status(service(ready))
    assert s["state"] == "failed" and "stopped while this update ran" in s["message"] and s["to"] == "v1.3.0"


def test_a_symlinked_database_is_never_snapshotted(ready):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (ready.tmp / "host-secret").write_text("root's file")
    (d / "data" / "hub.sqlite").symlink_to(ready.tmp / "host-secret")  # a server that turned on its host
    answer = ready("update", "--company", "boatyard", "--version", "v1.3.0")
    assert answer["error"] == "snapshot_failed" and "still on v1.2.3" in answer["detail"]
    assert not (d / "snapshots").exists() or not any((d / "snapshots").rglob("*"))


def test_an_older_cores_company_picks_up_its_updater_at_its_next_update(ready):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    # What an older core wrote: no updater, TICO_UPDATES=tico, the stock control volume, no token.
    env = envfile.parse((d / ".env").read_text())
    env = {k: v for k, v in env.items() if k not in ("TICO_UPDATER_URL", "TICO_CELL")} | {"TICO_UPDATES": "tico"}
    (d / ".env").write_text(envfile.render(env))
    override = (d / "compose.cell.yaml").read_text().replace("TICO_CELL:", "TICO_UPDATES:")
    (d / "compose.cell.yaml").write_text("\n".join(l for l in override.splitlines() if ":/control" not in l) + "\n")
    (d / "control" / cell.TOKEN_NAME).unlink()
    n = len(ready.system.calls)
    answer = ready("update", "--company", "boatyard", "--version", "v1.2.3")  # the release it runs
    assert answer["ok"] and answer["changed"] is True and answer["version"] == "v1.2.3"
    env = envfile.parse((d / ".env").read_text())
    assert env["TICO_UPDATER_URL"] == "http://10.208.0.1:8090" and env["TICO_CELL"] == "1" and "TICO_UPDATES" not in env
    assert "TICO_CELL:" in (d / "compose.cell.yaml").read_text() and len(token(ready)) >= 32
    assert any(c[-3:] == ["up", "-d", "--remove-orphans"] for c in ready.system.calls[n:])
    assert not (d / "snapshots").exists()  # the same release: no migration, no snapshot
    n = len(ready.system.calls)
    assert ready("update", "--company", "boatyard", "--version", "v1.2.3")["changed"] is False
    assert not any("up" in c or "stop" in c for c in ready.system.calls[n:])  # nothing changed: no restart


def test_a_carried_tico_updates_cannot_turn_the_updater_off(ready):
    args = move_args(
        ready,
        "--env-file",
        secret_file(ready.tmp, "extra", "TICO_UPDATES=tico\nTICO_CELL=0\nTICO_RUNNER_URL=https://runner.tico.team"),
    )
    answer = ready(*args)
    assert {"TICO_UPDATES", "TICO_CELL"} <= set(answer["ignored"])
    env = envfile.parse((ready.root / "companies" / "ticoteam" / ".env").read_text())
    assert "TICO_UPDATES" not in env and env["TICO_CELL"] == "1"


def test_init_runs_the_updater_from_its_own_core(host):
    host("init", "--json")
    unit = (host.etc / cell.UPDATER_UNIT).read_text()
    assert f"WorkingDirectory={ROOT}" in unit and f"-m setup.cell_updater --root {host.root}" in unit
    assert "KillMode=mixed" in unit and "TimeoutStopSec=" in unit
    host.system.fail["is-active --quiet tico-cell-updater"] = Result(3, "inactive")
    n = len(host.system.calls)
    assert host("init", "--json")["changed"] == ["updater"]  # stopped by hand: started again, not reinstalled
    assert ["systemctl", "start", "--no-block", cell.UPDATER_SERVICE] in host.system.calls[n:]


def test_the_listener_speaks_http_with_a_size_cap(ready):
    import http.client

    ready(*add_args(ready))
    svc = service(ready, bind=lambda index: ("127.0.0.1", 0), subnet=lambda index: "127.0.0.0/8")
    listener = U.Listener(svc, "boatyard", 0, svc.bind(0))
    try:
        port = listener.server_address[1]

        def call(method, path, body=None, auth="Bearer " + token(ready), headers=None):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request(method, path, body=body, headers={"Authorization": auth, **(headers or {})})
            r = c.getresponse()
            out = (r.status, json.loads(r.read()))
            c.close()
            return out

        assert call("GET", "/status") == (200, {"state": "idle", "from": "", "to": "", "message": ""})
        assert call("GET", "/status", auth="Bearer nope")[0] == 401
        assert call("POST", "/update", body=b"x" * (U.MAX_BODY + 1))[0] == 413
        assert call("GET", "/nothing")[0] == 404
        assert call("POST", "/update", body=b'{"version": "v1.3.0"}')[0] == 202
        for worker in list(svc.workers):
            worker.join(10)
        assert call("GET", "/status")[1]["state"] == "healthy"
    finally:
        listener.shutdown()
        listener.server_close()
    strict = service(ready, bind=lambda index: ("127.0.0.1", 0))  # the real subnet: loopback is not boatyard
    listener = U.Listener(strict, "boatyard", 0, strict.bind(0))
    try:
        c = http.client.HTTPConnection("127.0.0.1", listener.server_address[1], timeout=5)
        c.request("GET", "/status", headers={"Authorization": "Bearer " + token(ready)})
        assert c.getresponse().status == 403
        c.close()
    finally:
        listener.shutdown()
        listener.server_close()


def test_scan_gives_each_live_company_a_listener_and_drops_removed_ones(ready):
    ready(*add_args(ready, "alpha"))
    ready(*add_args(ready, "bravo"))
    svc = service(ready, bind=lambda index: ("127.0.0.1", 0))
    try:
        svc.scan()
        assert {s: l.index for s, l in svc.listeners.items()} == {"alpha": 0, "bravo": 1}
        ready("remove", "--company", "alpha")
        svc.scan()
        assert set(svc.listeners) == {"bravo"}
    finally:
        for listener in svc.listeners.values():
            listener.shutdown()
            listener.server_close()


# --- a release newer than the host's core runs with its own core --------------------------------------------------


def core_archive(path, tag="v1.3.0", extra=()):
    """GitHub's tag archive, as small as it can be: one top folder, the core's setup/ and compose.yaml (the stock one,
    marked, so a test can see which core's file the company got)."""
    top = f"tico-{tag[1:]}"
    with tarfile.open(path, "w:gz") as t:

        def add(name, data=b"", kind=tarfile.REGTYPE, link="", mode=0o644):
            info = tarfile.TarInfo(f"{top}/{name}" if name else top)
            info.type, info.linkname, info.mode, info.size = kind, link, mode, len(data)
            t.addfile(info, io.BytesIO(data) if data else None)

        add("", kind=tarfile.DIRTYPE, mode=0o755)
        add("setup", kind=tarfile.DIRTYPE, mode=0o755)
        add("setup/cell.py", b"# the core's cell\n")
        add("compose.yaml", (ROOT / "compose.yaml").read_bytes() + f"# core {tag}\n".encode())
        add("AGENTS.md", b"x\n")
        add("CLAUDE.md", kind=tarfile.SYMTYPE, link="AGENTS.md")
        for item in extra:
            item(t, top)
    return path


def child(host, answers=None):
    """A core's `cell update` run as the updater runs it: this test file's cell with the core folder's compose.yaml
    (its own is the marker), on the same fake Docker. Records each run; `answers` replaces the run's answer."""
    runs = []

    def run(argv, cwd, env):
        assert argv[:4] == [sys.executable, "-m", "setup", "cell"] and argv[-1] == "--json"
        # The worker holds no lock while the child runs: the child takes the company's itself.
        with cell.Cell(Path(env["TICO_CELL_ROOT"]), host.system, host.etc).lock("company-boatyard", timeout=0):
            pass
        runs.append((argv, Path(cwd), env))
        if answers is not None:
            return answers
        out = io.StringIO()
        code = cell.main(
            argv[4:],
            system=host.system,
            root=env["TICO_CELL_ROOT"],
            host_root=host.etc,
            compose_source=Path(cwd) / "compose.yaml",
            out=out,
        )
        return code, "a line that is not JSON\n" + out.getvalue()

    run.runs = runs
    return run


def fetcher(archive):
    fetched = []

    def fetch(url, dest):
        fetched.append(url)
        Path(dest).write_bytes(Path(archive).read_bytes())

    fetch.fetched = fetched
    return fetch


def test_a_release_newer_than_the_core_installs_its_core_and_runs_its_update(ready):
    ready(*add_args(ready))
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    fetch, run = fetcher(core_archive(ready.tmp / "core.tar.gz")), child(ready)
    svc = service(ready, core="v1.2.9", fetch=fetch, run_core=run)
    n = len(ready.system.calls)
    assert ask(svc, body={"version": "1.3.0", "from": "1.2.3"})[0] == 202
    s = status(svc)
    assert s["state"] == "healthy" and s["message"] == "updated with core v1.3.0; host init still at v1.2.9."
    assert s["snapshot"] and (d / "snapshots" / s["snapshot"] / "hub.sqlite").read_text() == "db v1"
    folder = ready.tmp / "cores" / "core-v1.3.0"
    assert fetch.fetched == [U.CORE_URL % "v1.3.0"] and (folder / "setup" / "cell.py").is_file()
    assert (folder / "CLAUDE.md").is_symlink() and not (folder / "tico-1.3.0").exists()  # the top folder stripped
    assert sorted(p.name for p in (ready.tmp / "cores").iterdir()) == ["core-v1.3.0"]  # no staging left
    ((argv, cwd, env),) = run.runs
    assert argv[4:] == ["update", "--company", "boatyard", "--version", "v1.3.0", "--json"] and cwd == folder
    assert env["TICO_CELL_ROOT"] == str(ready.root)
    assert (d / "compose.yaml").read_text().endswith("# core v1.3.0\n")  # the company's file is that core's
    assert record(ready)["version"] == "v1.3.0" and envfile.parse((d / ".env").read_text())["TICO_TAG"] == "v1.3.0"
    assert svc.diagnostics("boatyard")["note"] == "updated with core v1.3.0; host init still at v1.2.9"
    # Never `cell init` (it would restart this service; the router and tunnel are staff's): no systemctl, no init.
    assert not any("init" in a for a, *_ in run.runs) and not any(c[0] == "systemctl" for c in ready.system.calls[n:])


def test_an_installed_core_folder_is_used_as_it_is(ready):
    ready(*add_args(ready))
    folder = ready.tmp / "cores" / "core-v1.3.0"
    (folder / "setup").mkdir(parents=True)
    (folder / "setup" / "cell.py").write_text("# HQ's\n")
    shutil.copy(ROOT / "compose.yaml", folder / "compose.yaml")
    run = child(ready)
    svc = service(ready, core="v1.2.9", run_core=run)  # fetch: never
    assert ask(svc)[0] == 202 and status(svc)["state"] == "healthy" and run.runs[0][1] == folder
    assert (folder / "setup" / "cell.py").read_text() == "# HQ's\n"


def test_a_core_folder_with_no_cell_is_not_run(ready):
    ready(*add_args(ready))
    (ready.tmp / "cores" / "core-v1.3.0").mkdir(parents=True)  # half of someone else's install
    svc = service(ready, core="v1.2.9")
    assert ask(svc)[0] == 202
    s = status(svc)
    assert s["state"] == "failed" and "has no setup/cell.py" in s["message"] and record(ready)["version"] == "v1.2.3"


def _member(name, kind, link="", data=b""):
    def add(t, top):
        info = tarfile.TarInfo(name.replace("TOP", top))
        info.type, info.linkname, info.size = kind, link.replace("TOP", top), len(data)
        t.addfile(info, io.BytesIO(data) if data else None)

    return add


@pytest.mark.parametrize(
    "bad",
    [
        _member("/etc/cron.d/x", tarfile.REGTYPE),
        _member("TOP/../outside", tarfile.REGTYPE),
        _member("TOP/setup/../../outside", tarfile.REGTYPE),
        _member("TOP/up", tarfile.SYMTYPE, "../../etc"),
        _member("TOP/abs", tarfile.SYMTYPE, "/etc/passwd"),
        _member("TOP/hard", tarfile.LNKTYPE, "/etc/passwd"),
        _member("TOP/dev", tarfile.CHRTYPE),
        _member("TOP/blk", tarfile.BLKTYPE),
        _member("TOP/fifo", tarfile.FIFOTYPE),
        _member("elsewhere/x", tarfile.REGTYPE),
    ],
    ids=[
        "absolute",
        "dotdot",
        "nested dotdot",
        "link up",
        "link absolute",
        "hard link out",
        "char device",
        "block device",
        "fifo",
        "second top folder",
    ],
)
def test_a_core_archive_with_a_bad_member_installs_nothing(ready, bad):
    ready(*add_args(ready))
    before = (ready.root / "companies" / "boatyard" / ".env").read_text()
    svc = service(ready, core="v1.2.9", fetch=fetcher(core_archive(ready.tmp / "bad.tar.gz", extra=[bad])))
    n = len(ready.system.calls)
    assert ask(svc)[0] == 202
    s = status(svc)
    assert s["state"] == "failed" and s["message"].startswith("Not updated: could not install the v1.3.0 core: ")
    assert list((ready.tmp / "cores").iterdir()) == []  # no folder, no staging
    assert (ready.root / "companies" / "boatyard" / ".env").read_text() == before
    assert not (ready.tmp / "outside").exists() and ready.system.calls[n:] == []


def test_a_core_download_is_capped(ready, monkeypatch):
    monkeypatch.setattr(U, "CORE_MAX", 10)

    class Answer(io.BytesIO):
        def __exit__(self, *a):
            self.close()

    monkeypatch.setattr(U.urllib.request, "urlopen", lambda request, timeout: Answer(b"x" * 11))
    with pytest.raises(U.Refused, match="over"):
        U.fetch_archive(U.CORE_URL % "v1.3.0", ready.tmp / "a.tar.gz")


@pytest.mark.parametrize(
    "answer, state, restored, starts",
    [
        (
            {"ok": False, "error": "update_failed", "detail": "v1.3.0 did not come up; back on v1.2.3"},
            "rolled_back",
            True,
            "v1.3.0 did not come up",
        ),
        ({"ok": False, "error": "rollback_failed", "detail": "putting v1.2.3 back failed"}, "failed", False, "putting"),
        ({"ok": False, "error": "unhealthy", "detail": "no /healthz"}, "failed", False, "no /healthz"),
        ({"ok": False, "error": "busy", "detail": "another command holds boatyard"}, "failed", False, "Not updated: "),
        (None, "failed", False, "The v1.3.0 core's `cell update` gave no answer (exit 1)"),
    ],
)
def test_a_cores_update_answer_becomes_the_status(ready, answer, state, restored, starts):
    ready(*add_args(ready))
    folder = ready.tmp / "cores" / "core-v1.3.0"
    (folder / "setup").mkdir(parents=True)
    (folder / "setup" / "cell.py").write_text("")
    out = (1, json.dumps(answer) + "\n") if answer else (1, "")
    svc = service(ready, core="v1.2.9", run_core=child(ready, out))
    assert ask(svc)[0] == 202
    s = status(svc)
    assert (s["state"], s["restored"]) == (state, restored) and s["message"].startswith(starts)
    assert len(svc.diagnostics("boatyard")["errors"]) == 1


def test_latest_beyond_the_core_is_checked_as_published_before_any_install(ready):
    ready(*add_args(ready))
    ready.system.release = "v1.4.0"
    ready.system.unpublished.add("v1.4.0")  # a release GitHub lists but whose files are not up yet
    svc = service(ready, core="v1.2.9")  # fetch: never
    assert ask(svc, body={"version": "latest"})[0] == 202 and "not a published release" in status(svc)["message"]


def test_the_cores_release_is_its_folders_name_when_it_has_no_installer_file():
    assert U.host_core(Path("/opt/tico-cell/core-v1.4.0")) == "v1.4.0"
    assert U.host_core(Path("/opt/tico-cell/core")) == ""  # the pre-versioned folder: every newer release gets its own


# --- retired company page hosts -------------------------------------------------------------------
# The Company page is retired. A record an older core wrote may still carry `page_host` (and `page_pending`), cell.json
# `page_domain`, the company's .env TICO_READER_ORIGIN and the cell a pages/ folder: each still loads, none is routed,
# and the next write of each drops it.


def page_company(state="running", slug="acme", page="acme.tico.page", port=20000):
    return {"slug": slug, "domain": f"{slug}.tico.team", "port": port, "page_host": page, "state": state}


def leave_a_page_host(host, slug="acme", page="acme.tico.page"):
    """What an older core left on a company it gave a page host: the record's host, its origin in .env and a folder."""
    path = host.root / "companies" / slug / "company.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "page_host": page, "page_pending": True}))
    env = host.root / "companies" / slug / ".env"
    env.write_text(env.read_text() + f"TICO_READER_ORIGIN=https://{page}\n")
    (host.root / "pages" / slug).mkdir(parents=True, exist_ok=True)
    (host.root / "pages" / slug / "release.txt").write_text("left")


@pytest.mark.parametrize("state", ["running", "sleeping", "stopped"])
def test_a_page_host_left_on_a_record_gets_no_site_of_its_own_in_the_router(state):
    """Whatever the company's state, the old page host falls to the router's catch-all 404, as every unknown host does,
    and never reaches the company's server or the wake service."""
    text = cell.router_config([page_company(state), page_company(state, "beta", "beta.tico.page", 20001)])
    assert "tico.page" not in text and "/pages" not in text
    assert 'respond "No Tico company at this address." 404' in text


def test_a_page_host_left_on_a_record_is_not_a_host_of_the_company_or_the_tunnel():
    assert cell.app_hosts(page_company()) == ["acme.tico.team"]
    assert cell.tunnel_hosts("tico.team", [page_company(slug="beta", page="beta.example.com")]) == []
    assert not hasattr(cell, "hosts_of") and not hasattr(cell, "page_site")


def test_the_cell_front_door_uses_the_same_images_as_compose():
    compose = Path(__file__).resolve().parents[2] / "compose.yaml"
    services = yaml.safe_load(compose.read_text())["services"]
    assert cell.ROUTER_IMAGE == services["caddy"]["image"]
    assert cell.TUNNEL_IMAGE == services["cloudflared"]["image"]


def test_the_router_mounts_nothing_of_the_cell_but_its_own_config():
    text = cell.edge_compose(Path("/opt/cell"), tunnel=False)
    assert "/opt/cell/pages" not in text and "/opt/cell/companies" not in text
    assert "      - /opt/cell/router:/etc/caddy:ro" in text


def test_add_still_takes_an_older_callers_page_host_and_ignores_it(ready):
    """HQ's provisioning still sends --page-host; it is accepted so a new company still comes up, and nothing of it is
    kept: no record field, no folder, no setting and no route."""
    assert ready(*add_args(ready, "acme", "--page-host", "acme.tico.page"))["ok"]
    assert "page_host" not in record(ready, "acme")
    assert not (ready.root / "pages").exists()
    assert "TICO_READER_ORIGIN" not in (ready.root / "companies" / "acme" / ".env").read_text()
    assert "TICO_READER_ORIGIN" not in (ready.root / "companies" / "acme" / "compose.cell.yaml").read_text()
    assert "acme.tico.page" not in caddyfile(ready)
    assert ready(*add_args(ready, "bravo", "--page-host", "acme.tico.page"))["ok"]  # no longer a host anyone holds


def test_adding_again_drops_a_page_host_an_older_core_left(ready):
    ready(*add_args(ready, "acme"))
    leave_a_page_host(ready)
    assert ready(*add_args(ready, "acme"))["ok"]
    assert "page_host" not in record(ready, "acme") and "page_pending" not in record(ready, "acme")
    assert "TICO_READER_ORIGIN" not in (ready.root / "companies" / "acme" / ".env").read_text()


@pytest.mark.parametrize("version", ["v1.2.3", "v1.3.0"])
def test_an_update_retires_a_page_host_an_older_core_left(ready, version):
    """An older core's router served the page folder, its record named the host and its .env the reader origin. A
    routine update (the same release or a new one) rewrites and reloads the router without the host, and drops the
    record's host and the origin, so the old record still loads and nothing is left pointing at the folder."""
    ready(*add_args(ready, "acme"))
    leave_a_page_host(ready)
    path = ready.root / "router" / "Caddyfile"
    path.write_text("http://acme.tico.page:8080 {\n\troot * /pages/acme\n\tfile_server\n}\n")
    before = ready.system.argv_text()
    assert ready("update", "--company", "acme", "--version", version)["ok"]
    assert "acme.tico.page" not in path.read_text() and "/pages/" not in path.read_text()
    assert "caddy reload" in ready.system.argv_text()[len(before) :]
    assert "page_host" not in record(ready, "acme") and "page_pending" not in record(ready, "acme")
    assert "TICO_READER_ORIGIN" not in (ready.root / "companies" / "acme" / ".env").read_text()
    assert "TICO_READER_ORIGIN" not in (ready.root / "companies" / "acme" / "compose.cell.yaml").read_text()


def test_list_and_status_do_not_show_a_page_host_an_older_core_left(ready):
    ready(*add_args(ready, "acme"))
    leave_a_page_host(ready)
    assert "page_host" not in ready("list")["companies"][0]
    status = ready("status", "--company", "acme", "--json")
    assert "page_host" not in status and "page_url" not in status


@pytest.mark.parametrize("keep", [False, True])
def test_remove_deletes_a_page_folder_an_older_core_left_unless_data_is_kept(ready, keep):
    ready(*add_args(ready, "acme"))
    leave_a_page_host(ready)
    assert ready("remove", "--company", "acme", *(["--keep-data"] if keep else []))["removed"] is True
    assert (ready.root / "pages" / "acme").exists() is keep


def test_init_drops_the_page_domain_and_its_wildcard_route_an_older_core_saved(tunneled):
    """An older core's `init --page-domain` saved the domain and routed `*.<page domain>` to the router. The next init
    (the step that moves a cell to a new core) writes the tunnel's routes without it and drops it from cell.json, so
    no route is left for a page host; the operator removes the DNS record (docs/cell.md)."""
    routes = tunneled.root / "tunnel" / "cloudflared.yml"
    saved = json.loads((tunneled.root / "cell.json").read_text())
    (tunneled.root / "cell.json").write_text(json.dumps({**saved, "page_domain": "tico.page"}))
    routes.write_text(
        routes.read_text().replace(
            '  - service: http_status:404',
            '  - hostname: "*.tico.page"\n    service: http://127.0.0.1:8080\n  - service: http_status:404',
        )
    )
    answer = tunneled("init", "--json")
    assert answer["ok"] and "page_domain" not in answer
    assert "tico.page" not in routes.read_text()
    assert routes.read_text() == cell.tunnel_config("tico.team")
    assert "page_domain" not in json.loads((tunneled.root / "cell.json").read_text())


def test_a_company_added_after_a_page_host_was_left_does_not_route_it_through_the_tunnel(tunneled):
    tunneled(*add_args(tunneled, "acme"))
    leave_a_page_host(tunneled, page="acme.example.com")  # outside the cell's wildcard: an older core routed it alone
    assert tunneled(*add_args(tunneled, "bravo"))["ok"]
    assert "acme.example.com" not in (tunneled.root / "tunnel" / "cloudflared.yml").read_text()


# --- the Slack gateway (`set-slack`) -------------------------------------------------------------------------------

import yaml  # noqa: E402


def services_of(host, slug="boatyard"):
    return yaml.safe_load((host.root / "companies" / slug / "compose.cell.yaml").read_text())["services"]


def env_of(host, slug="boatyard"):
    return envfile.parse((host.root / "companies" / slug / ".env").read_text())


def test_a_company_has_no_slack_gateway_until_staff_turn_it_on(ready):
    ready(*add_args(ready))
    assert "COMPOSE_PROFILES" not in env_of(ready) and set(services_of(ready)) == {"server"}
    assert "slack" not in record(ready) and "slack" not in ready("status", "--company", "boatyard")
    assert ready.system.slack == {} and " slack" not in ready.system.argv_text()
    ready("update", "--company", "boatyard", "--version", "v1.3.0")
    assert "COMPOSE_PROFILES" not in env_of(ready) and set(services_of(ready)) == {"server"}


def test_set_slack_on_starts_an_isolated_gateway_beside_the_running_server(ready):
    ready(*add_args(ready))
    server = services_of(ready)["server"]
    d = ready.root / "companies" / "boatyard"
    answer = ready("set-slack", "--company", "boatyard", "on")
    assert answer == {"ok": True, "company": "boatyard", "slack": True, "changed": True, "ready_ms": answer["ready_ms"]}
    assert record(ready)["slack"] is True and env_of(ready)["COMPOSE_PROFILES"] == "slack"
    services = services_of(ready)
    # Docker's initial startup grace matches the cell's default.
    probe = next(
        line
        for line in (ROOT / "Dockerfile").read_text().splitlines()
        if line.startswith("HEALTHCHECK ") and "/healthz" in line
    )
    flags = dict(re.findall(r"--([a-z-]+)=(\d+)", probe))
    grace = int(services["server"]["healthcheck"]["start_period"].removesuffix("s"))
    assert grace + (int(flags["retries"]) - 1) * int(flags["interval"]) == cell.HEALTH_TIMEOUT
    assert services["server"] == server  # the server's config is the same, so `up -d` does not recreate it
    assert services["slack"] == {
        "mem_limit": cell.SLACK_MEMORY,
        "memswap_limit": cell.SLACK_MEMORY,
        "environment": {"TICO_CELL": None},
        "labels": {cell.LABEL: "boatyard"},
        "volumes": [f"{d / 'data'}:/data"],  # its own data folder in place of the stock volume, and no control/
    }
    assert ready.system.slack["boatyard"][0] == "running"
    # The gateway carries the company's label, but the company's state is still its server's.
    status = ready("status", "--company", "boatyard")
    assert status["state"] == "running" and status["container"] == {"state": "running", "health": "healthy"}
    assert status["slack"] is True and status["slack_container"]["state"] == "running"
    assert ready("list")["companies"][0]["state"] == "running" and ready("list")["companies"][0]["slack"] is True
    calls = len(ready.system.calls)
    assert ready("set-slack", "--company", "boatyard", "on") | {"ready_ms": 0} == answer | {
        "ready_ms": 0,
        "changed": False,
    }
    assert "up -d" not in " ".join(" ".join(c) for c in ready.system.calls[calls:])


def test_the_stock_slack_service_needs_nothing_the_override_does_not_replace():
    # The override isolates the gateway by replacing its one volume; another mount, port or network in compose.yaml
    # would reach the gateway unreplaced.
    slack = yaml.safe_load((ROOT / "compose.yaml").read_text())["services"]["slack"]
    assert slack["profiles"] == ["slack"] and slack["volumes"] == ["tico-data:/data"]
    assert "ports" not in slack and "networks" not in slack and "network_mode" not in slack


def test_the_slack_gateway_survives_add_and_update_and_a_hand_edit(ready):
    ready(*add_args(ready))
    ready("set-slack", "--company", "boatyard", "on")
    assert ready(*add_args(ready))["changed"] is False and record(ready)["slack"] is True
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    assert ready("update", "--company", "boatyard", "--version", "v1.3.0")["ok"]
    assert "stop slack server" in ready.system.argv_text()  # the gateway writes the database too: stopped first
    assert (
        record(ready)["slack"] is True
        and env_of(ready)["COMPOSE_PROFILES"] == "slack"
        and "slack" in services_of(ready)
    )
    assert ready.system.slack["boatyard"][0] == "running"
    env = (d / ".env").read_text()
    (d / ".env").write_text("".join(line for line in env.splitlines(True) if not line.startswith("COMPOSE_PROFILES=")))
    assert ready("update", "--company", "boatyard", "--version", "v1.3.0")["changed"] is True
    assert env_of(ready)["COMPOSE_PROFILES"] == "slack"


def test_set_slack_off_removes_the_gateway_and_its_settings(ready):
    ready(*add_args(ready))
    before = (ready.root / "companies" / "boatyard" / "compose.cell.yaml").read_text()
    ready("set-slack", "--company", "boatyard", "on")
    answer = ready("set-slack", "--company", "boatyard", "off")
    assert answer == {"ok": True, "company": "boatyard", "slack": False, "changed": True, "ready_ms": 0}
    assert "--profile slack rm --stop --force slack" in ready.system.argv_text()
    assert ready.system.slack == {} and "slack" not in record(ready) and "COMPOSE_PROFILES" not in env_of(ready)
    assert (ready.root / "companies" / "boatyard" / "compose.cell.yaml").read_text() == before
    assert ready("set-slack", "--company", "boatyard", "off")["changed"] is False
    ready("update", "--company", "boatyard", "--version", "v1.3.0")
    assert ready.system.slack == {} and "COMPOSE_PROFILES" not in env_of(ready)


def test_a_gateway_that_cannot_be_removed_stays_on(ready):
    ready(*add_args(ready))
    ready("set-slack", "--company", "boatyard", "on")
    ready.system.fail["rm --stop --force slack"] = Result(1, "", "cannot remove")
    assert ready("set-slack", "--company", "boatyard", "off")["error"] == "docker_failed"
    assert record(ready)["slack"] is True and env_of(ready)["COMPOSE_PROFILES"] == "slack"


def test_update_never_copies_the_database_while_the_gateway_still_runs(ready):
    ready(*add_args(ready))
    ready("set-slack", "--company", "boatyard", "on")
    d = ready.root / "companies" / "boatyard"
    (d / "data" / "hub.sqlite").write_text("db v1")
    run = ready.system.run

    def stubborn(argv, **kw):
        result = run(argv, **kw)
        if "stop" in argv:
            ready.system.slack["boatyard"] = ("running", "Up 3 seconds")
        return result

    ready.system.run = stubborn
    answer = ready("update", "--company", "boatyard", "--version", "v1.3.0")
    assert answer["error"] == "stop_failed" and "slack container is still running" in answer["detail"]
    assert not (d / "snapshots").exists() and record(ready)["version"] == "v1.2.3"


def test_the_gateway_sleeps_and_wakes_with_its_server(ready):
    ready(*add_args(ready))
    ready("sleep", "--company", "boatyard")
    answer = ready("set-slack", "--company", "boatyard", "on")
    assert answer["ok"] and answer["ready_ms"] == 0 and ready.system.slack == {}  # a sleeping company is not woken
    assert ready("wake", "--company", "boatyard")["ok"] and ready.system.slack["boatyard"][0] == "running"
    assert ready("sleep", "--company", "boatyard")["ok"] and ready.system.slack["boatyard"][0] == "exited"
    assert ready("start", "--company", "boatyard")["ok"] and ready.system.slack["boatyard"][0] == "running"
    assert ready("stop", "--company", "boatyard")["ok"] and ready.system.slack["boatyard"][0] == "exited"


def test_set_slack_refuses_an_unknown_company_or_state(ready):
    assert ready("set-slack", "--company", "nobody", "on")["error"] == "not_found"
    ready(*add_args(ready))
    assert ready("set-slack", "--company", "boatyard", "yes")["error"] == "bad_args"
    assert "slack" not in record(ready)


@pytest.mark.slow
def test_compose_gives_the_gateway_only_the_companys_own_data_network_and_limits(ready):
    # Compose's own merge of the stock file and the override, as the cell runs it.
    import shutil

    if not shutil.which("docker") or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("docker compose is not on this machine")
    ready(*add_args(ready))
    ready("set-slack", "--company", "boatyard", "on")
    d = ready.root / "companies" / "boatyard"
    argv = cell.Cell(ready.root, ready.system).compose("boatyard", "config", "--format", "json")
    run = subprocess.run(argv, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr[-800:]
    slack = json.loads(run.stdout)["services"]["slack"]
    assert [(v["source"], v["target"]) for v in slack["volumes"]] == [(str(d / "data"), "/data")]
    assert list(slack["networks"]) == ["default"] and not slack.get("ports")
    assert slack["labels"] == {cell.LABEL: "boatyard"} and slack["mem_limit"] == str(1024**3)


def test_init_installs_the_pinned_py_spy_once_and_a_bad_download_never_fails_it(host, monkeypatch):
    import hashlib
    import zipfile

    binary = b"\x7fELF fake py-spy"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(cell.PY_SPY_MEMBER, binary)
    wheel, url = buf.getvalue(), "https://files.example/py_spy.whl"
    sha = lambda b: hashlib.sha256(b).hexdigest()  # noqa: E731 - a name for the pins below
    monkeypatch.setattr(cell, "PY_SPY_WHEELS", {"aarch64": (url, sha(wheel), sha(binary))})
    host.system.downloads[url] = wheel[:-1] + b"x"  # not what was pinned
    first = host("init", "--json")
    assert first["ok"] and "sha256" in first["py_spy"] and not (host.etc / cell.PY_SPY).exists()
    host.system.downloads[url] = wheel
    second = host("init", "--json")
    spy = host.etc / cell.PY_SPY
    assert second["ok"] and "py-spy" in second["changed"] and "py_spy" not in second
    assert spy.read_bytes() == binary and stat.S_IMODE(spy.stat().st_mode) == 0o755
    n = len(host.system.calls)
    third = host("init", "--json")
    assert third["changed"] == [] and "py_spy" not in third
    assert not any("py-spy" in " ".join(c) for c in host.system.calls[n:])  # known by its hash, never run
    spy.write_bytes(b"something else")  # a hand-installed binary of another version is replaced
    assert "py-spy" in host("init", "--json")["changed"] and spy.read_bytes() == binary
    host.system.arch = "riscv64"
    spy.unlink()
    assert "riscv64" in host("init", "--json")["py_spy"]


def test_profile_answers_the_debug_tool_refusal(ready):
    answer = ready("profile", "--company", "nobody", "--seconds", "10")
    assert answer == {
        "ok": False,
        "error": "profile_failed",
        "detail": "refused: company: no such company on this host",
    }
