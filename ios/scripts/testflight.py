#!/usr/bin/env python3
"""Build, sign, verify, and upload the Tico iOS app to TestFlight.

Works both in GitHub Actions (temporary keychain from IOS_DIST_CERT_P12 and
key from IOS_ASC_KEY_P8) and locally (login keychain and key in
~/.appstoreconnect/private_keys/AuthKey_<KEY_ID>.p8). Never submits to App
Store Review; Tico Internal automatically receives every valid upload.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import plistlib
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ASC_BASE = "https://api.appstoreconnect.apple.com/v1"
TEAM_ID = "TQG8Y8W3J7"
APP_BUNDLE_ID = "team.tico.ios"
WIDGET_BUNDLE_ID = "team.tico.ios.widgets"
APP_PROFILE_NAME = "Tico iOS AppStore"
WIDGET_PROFILE_NAME = "Tico iOS Widgets AppStore"
REPO_ROOT = Path(__file__).resolve().parents[2]
IOS_DIR = REPO_ROOT / "ios"


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def der_ecdsa_to_p1363(der: bytes, coord_len: int = 32) -> bytes:
    """Convert an ASN.1 DER ECDSA signature into raw IEEE P1363 (r || s) bytes."""
    idx = 0
    if len(der) < 8 or der[idx] != 0x30:
        raise ValueError("Invalid DER ECDSA signature: missing SEQUENCE tag")
    idx += 1
    seq_len = der[idx]
    idx += 1
    if seq_len & 0x80:
        num = seq_len & 0x7F
        seq_len = int.from_bytes(der[idx : idx + num], "big")
        idx += num
    if idx + seq_len != len(der):
        raise ValueError("Invalid DER ECDSA signature: sequence length mismatch")

    coords: list[bytes] = []
    for _ in range(2):
        if der[idx] != 0x02:
            raise ValueError("Invalid DER ECDSA signature: missing INTEGER tag")
        idx += 1
        int_len = der[idx]
        idx += 1
        if int_len & 0x80:
            num = int_len & 0x7F
            int_len = int.from_bytes(der[idx : idx + num], "big")
            idx += num
        raw = der[idx : idx + int_len].lstrip(b"\x00")
        idx += int_len
        if len(raw) > coord_len:
            raise ValueError("ECDSA coordinate exceeds P-256 width")
        coords.append(raw.rjust(coord_len, b"\x00"))
    return coords[0] + coords[1]


def make_asc_jwt(key_id: str, issuer_id: str, key_path: Path, ttl_seconds: int = 900) -> str:
    now = int(time.time())
    header = {"alg": "ES256", "kid": key_id, "typ": "JWT"}
    payload = {
        "iss": issuer_id,
        "iat": now - 30,
        "exp": now + ttl_seconds,
        "aud": "appstoreconnect-v1",
    }
    signing_input = (
        b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
        + "."
        + b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    ).encode("ascii")

    proc = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", str(key_path)],
        input=signing_input,
        capture_output=True,
        check=True,
    )
    sig = der_ecdsa_to_p1363(proc.stdout, coord_len=32)
    return signing_input.decode("ascii") + "." + b64url(sig)


class ASCClient:
    """Minimal App Store Connect REST v1 client using stdlib and openssl."""

    def __init__(self, key_id: str, issuer_id: str, key_path: Path) -> None:
        self.key_id = key_id
        self.issuer_id = issuer_id
        self.key_path = key_path
        self._token = ""
        self._token_exp = 0.0

    def _token_value(self) -> str:
        if time.time() >= self._token_exp - 60:
            self._token = make_asc_jwt(self.key_id, self.issuer_id, self.key_path, ttl_seconds=900)
            self._token_exp = time.time() + 900
        return self._token

    def request(
        self,
        method: str,
        path: str,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        allow_statuses: tuple[int, ...] = (),
    ) -> tuple[int, dict[str, Any]]:
        url = f"{ASC_BASE}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self._token_value()}",
            "Accept": "application/json",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"

        last_err: Exception | None = None
        for attempt in range(4):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read()
                    return resp.status, (json.loads(raw) if raw else {})
            except urllib.error.HTTPError as exc:
                raw = exc.read()
                try:
                    parsed: dict[str, Any] = json.loads(raw) if raw else {}
                except (ValueError, UnicodeDecodeError):
                    parsed = {"raw": raw.decode("utf-8", errors="replace")}
                if exc.code in allow_statuses:
                    return exc.code, parsed
                if exc.code in (429, 500, 502, 503, 504) and attempt < 3:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise RuntimeError(f"ASC {method} {path} failed with HTTP {exc.code}: {parsed}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_err = exc
                if attempt < 3:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise
        raise RuntimeError(f"ASC {method} {path} failed after retries") from last_err


def run_cmd(cmd: list[str], *, quiet: bool = False) -> subprocess.CompletedProcess[str]:
    print("+", " ".join(cmd), flush=True)
    if quiet:
        proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
        if proc.returncode != 0:
            sys.stderr.write(proc.stdout[-4000:])
            sys.stderr.write(proc.stderr[-4000:])
            proc.check_returncode()
        return proc
    return subprocess.run(cmd, text=True, check=True)


@contextmanager
def signing_keychain(team_id: str) -> Generator[tuple[str, str, Path | None]]:
    """Return (identity_sha1, cert_serial_hex, keychain_path) using a temp keychain in CI or login locally."""
    p12_b64 = os.environ.get("IOS_DIST_CERT_P12", "").strip()
    p12_pw = os.environ.get("IOS_DIST_CERT_PASSWORD", "")
    if not p12_b64:
        sha, serial = find_signing_identity(team_id, keychain=None)
        yield sha, serial, None
        return

    if not p12_pw:
        raise RuntimeError("IOS_DIST_CERT_PASSWORD must be set when IOS_DIST_CERT_P12 is set")

    existing_out = subprocess.run(
        ["security", "list-keychains", "-d", "user"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    existing_keychains = [line.strip().strip('"') for line in existing_out.splitlines() if line.strip()]

    with tempfile.TemporaryDirectory(prefix="tico-ios-kc-") as td:
        tmp = Path(td)
        kc_path = tmp / "signing.keychain-db"
        p12_path = tmp / "dist.p12"
        p12_path.write_bytes(base64.b64decode(p12_b64))
        kc_pw = secrets.token_urlsafe(24)

        subprocess.run(["security", "create-keychain", "-p", kc_pw, str(kc_path)], check=True)
        subprocess.run(["security", "set-keychain-settings", "-lut", "21600", str(kc_path)], check=True)
        subprocess.run(["security", "unlock-keychain", "-p", kc_pw, str(kc_path)], check=True)
        try:
            subprocess.run(
                ["security", "list-keychains", "-d", "user", "-s", str(kc_path), *existing_keychains],
                check=True,
            )
            subprocess.run(
                [
                    "security",
                    "import",
                    str(p12_path),
                    "-k",
                    str(kc_path),
                    "-P",
                    p12_pw,
                    "-A",
                    "-t",
                    "cert",
                    "-f",
                    "pkcs12",
                ],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                [
                    "security",
                    "set-key-partition-list",
                    "-S",
                    "apple-tool:,apple:,codesign:",
                    "-s",
                    "-k",
                    kc_pw,
                    str(kc_path),
                ],
                check=True,
                capture_output=True,
            )
            sha, serial = find_signing_identity(team_id, keychain=kc_path)
            yield sha, serial, kc_path
        finally:
            subprocess.run(["security", "list-keychains", "-d", "user", "-s", *existing_keychains], check=False)
            subprocess.run(["security", "delete-keychain", str(kc_path)], check=False)


def find_signing_identity(team_id: str, keychain: Path | None) -> tuple[str, str]:
    """Find the Apple Distribution identity SHA-1 and certificate serial number for team_id."""
    cmd = ["security", "find-identity", "-v", "-p", "codesigning"]
    if keychain is not None:
        cmd.append(str(keychain))
    out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout

    sha = ""
    for line in out.splitlines():
        if "Apple Distribution" in line and team_id in line:
            parts = line.strip().split()
            if len(parts) >= 2:
                sha = parts[1]
                break
    if not sha:
        raise RuntimeError(f"Apple Distribution identity for {team_id} not found in keychain")

    cert_cmd = ["security", "find-certificate", "-a", "-c", "Apple Distribution", "-p"]
    if keychain is not None:
        cert_cmd.append(str(keychain))
    pem_bundle = subprocess.run(cert_cmd, capture_output=True, text=True, check=True).stdout
    for block in pem_bundle.split("-----END CERTIFICATE-----"):
        if "-----BEGIN CERTIFICATE-----" not in block:
            continue
        pem = block.strip() + "\n-----END CERTIFICATE-----\n"
        fp = subprocess.run(
            ["openssl", "x509", "-noout", "-fingerprint", "-sha1", "-serial"],
            input=pem,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        cert_sha = ""
        cert_serial = ""
        for line in fp.splitlines():
            if "Fingerprint=" in line:
                cert_sha = line.split("=", 1)[1].replace(":", "").strip().upper()
            elif line.startswith("serial="):
                cert_serial = line.split("=", 1)[1].strip().upper().lstrip("0")
        if cert_sha == sha.upper() and cert_serial:
            return sha, cert_serial
    raise RuntimeError(f"Could not read certificate serial for signing identity {sha}")


@contextmanager
def asc_key_file(key_id: str) -> Generator[Path]:
    """Place IOS_ASC_KEY_P8 where xcrun altool expects it (~/.appstoreconnect/private_keys) in CI."""
    p8_content = os.environ.get("IOS_ASC_KEY_P8", "").strip()
    key_dir = Path.home() / ".appstoreconnect" / "private_keys"
    default_path = key_dir / f"AuthKey_{key_id}.p8"

    if not p8_content:
        explicit = os.environ.get("IOS_ASC_KEY_PATH", "").strip()
        path = Path(explicit) if explicit else default_path
        if not path.is_file():
            raise RuntimeError(f"ASC API key not found at {path} (and IOS_ASC_KEY_P8 is unset)")
        yield path
        return

    key_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(key_dir, 0o700)
    existed = default_path.exists()
    if existed:
        raise RuntimeError(f"Refusing to overwrite existing {default_path} when IOS_ASC_KEY_P8 is set")
    default_path.write_text(p8_content + "\n", encoding="utf-8")
    os.chmod(default_path, 0o600)
    try:
        yield default_path
    finally:
        default_path.unlink(missing_ok=True)


def find_asc_certificate_id(client: ASCClient, serial_hex: str) -> str:
    _, res = client.request("GET", "/certificates", params={"filter[certificateType]": "DISTRIBUTION", "limit": "50"})
    target = serial_hex.upper().lstrip("0")
    for cert in res.get("data", []):
        c_serial = str(cert.get("attributes", {}).get("serialNumber", "")).upper().lstrip("0")
        if c_serial == target:
            return str(cert["id"])
    raise RuntimeError(f"No active DISTRIBUTION certificate in App Store Connect matches serial {serial_hex}")


def find_bundle_id(client: ASCClient, identifier: str) -> str:
    _, res = client.request("GET", "/bundleIds", params={"filter[identifier]": identifier})
    for row in res.get("data", []):
        if row.get("attributes", {}).get("identifier") == identifier:
            return str(row["id"])
    raise RuntimeError(f"Bundle ID {identifier} is not registered in App Store Connect")


def ensure_app_store_profiles(client: ASCClient, cert_id: str) -> dict[str, dict[str, str]]:
    """Fetch or recreate IOS_APP_STORE profiles bound to cert_id and install them for Xcode."""
    targets = [
        (APP_PROFILE_NAME, APP_BUNDLE_ID),
        (WIDGET_PROFILE_NAME, WIDGET_BUNDLE_ID),
    ]
    prof_dirs = [
        Path.home() / "Library/Developer/Xcode/UserData/Provisioning Profiles",
        Path.home() / "Library/MobileDevice/Provisioning Profiles",
    ]
    for d in prof_dirs:
        d.mkdir(parents=True, exist_ok=True)

    _, existing_res = client.request(
        "GET", "/profiles", params={"filter[profileType]": "IOS_APP_STORE", "limit": "100"}
    )
    existing_by_name = {
        str(p["attributes"]["name"]): p for p in existing_res.get("data", []) if p.get("attributes", {}).get("name")
    }

    installed: dict[str, dict[str, str]] = {}
    for prof_name, bundle_id in targets:
        existing = existing_by_name.get(prof_name)
        profile_data: dict[str, Any] | None = None
        if existing and existing.get("attributes", {}).get("profileState") == "ACTIVE":
            # Verify the active profile includes the signing certificate we are using.
            _, certs_res = client.request("GET", f"/profiles/{existing['id']}/certificates")
            cert_ids = {str(c["id"]) for c in certs_res.get("data", [])}
            if cert_id in cert_ids:
                profile_data = existing
                print(f"[ok] Reusing active profile {prof_name} (id={existing['id']})", flush=True)
            else:
                client.request("DELETE", f"/profiles/{existing['id']}", allow_statuses=(204, 404))
        elif existing:
            client.request("DELETE", f"/profiles/{existing['id']}", allow_statuses=(204, 404))

        if profile_data is None:
            bid_id = find_bundle_id(client, bundle_id)
            _, created = client.request(
                "POST",
                "/profiles",
                body={
                    "data": {
                        "type": "profiles",
                        "attributes": {"name": prof_name, "profileType": "IOS_APP_STORE"},
                        "relationships": {
                            "bundleId": {"data": {"type": "bundleIds", "id": bid_id}},
                            "certificates": {"data": [{"type": "certificates", "id": cert_id}]},
                        },
                    }
                },
            )
            profile_data = created["data"]
            print(f"[ok] Created profile {prof_name} (id={profile_data['id']})", flush=True)

        attrs = profile_data["attributes"]
        raw = base64.b64decode(attrs["profileContent"])
        uuid = str(attrs["uuid"])
        for d in prof_dirs:
            (d / f"{uuid}.mobileprovision").write_bytes(raw)
        installed[bundle_id] = {"name": prof_name, "uuid": uuid}
    return installed


def find_app(client: ASCClient, bundle_id: str) -> dict[str, Any]:
    _, res = client.request("GET", "/apps", params={"filter[bundleId]": bundle_id})
    for app in res.get("data", []):
        if app.get("attributes", {}).get("bundleId") == bundle_id:
            return app
    raise RuntimeError(f"App Store Connect app record for {bundle_id} not found")


def next_build_number(client: ASCClient, app_id: str) -> int:
    _, res = client.request("GET", "/builds", params={"filter[app]": app_id, "sort": "-version", "limit": "20"})
    highest = 0
    for build in res.get("data", []):
        ver = str(build.get("attributes", {}).get("version", ""))
        if ver.isdigit():
            highest = max(highest, int(ver))
    return highest + 1


def make_full_entitlements(base_plist: Path, bundle_id: str, out_plist: Path) -> None:
    with base_plist.open("rb") as fp:
        data = plistlib.load(fp)
    data["application-identifier"] = f"{TEAM_ID}.{bundle_id}"
    data["com.apple.developer.team-identifier"] = TEAM_ID
    data["get-task-allow"] = False
    data["beta-reports-active"] = True
    with out_plist.open("wb") as fp:
        plistlib.dump(data, fp)


def wait_for_build(client: ASCClient, app_id: str, build_number: int, timeout_s: int = 1200) -> dict[str, Any]:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        _, res = client.request(
            "GET",
            "/builds",
            params={"filter[app]": app_id, "filter[version]": str(build_number), "limit": "5"},
        )
        builds = res.get("data", [])
        if builds:
            build = builds[0]
            state = str(build.get("attributes", {}).get("processingState", "UNKNOWN"))
            print(f"[poll] Build {build_number} (id={build['id']}) processingState={state}", flush=True)
            if state == "VALID":
                return build
            if state in ("FAILED", "INVALID"):
                raise RuntimeError(f"Build {build_number} failed Apple processing: {state}")
        else:
            print(f"[poll] Waiting for build {build_number} to appear in App Store Connect...", flush=True)
        time.sleep(20)
    raise TimeoutError(f"Timed out waiting for build {build_number} to become VALID")


def self_test() -> None:
    """Verify ES256 JWT + DER-to-P1363 signing using a throwaway P-256 keypair."""
    with tempfile.TemporaryDirectory(prefix="tico-jwt-test-") as td:
        tmp = Path(td)
        priv = tmp / "test.p8"
        pub = tmp / "test.pub"
        subprocess.run(
            ["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(priv)],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["openssl", "pkey", "-in", str(priv), "-pubout", "-out", str(pub)], check=True, capture_output=True
        )
        token = make_asc_jwt("TESTKEY123", "00000000-0000-0000-0000-000000000000", priv)
        parts = token.split(".")
        assert len(parts) == 3, "JWT must have 3 segments"
        raw_sig = base64.urlsafe_b64decode(parts[2] + "=" * (-len(parts[2]) % 4))
        assert len(raw_sig) == 64, f"Expected 64-byte P1363 signature, got {len(raw_sig)}"

        def int_der(b: bytes) -> bytes:
            b = b.lstrip(b"\x00") or b"\x00"
            if b[0] & 0x80:
                b = b"\x00" + b
            return bytes([0x02, len(b)]) + b

        seq = int_der(raw_sig[:32]) + int_der(raw_sig[32:])
        sig_file = tmp / "sig.der"
        sig_file.write_bytes(bytes([0x30, len(seq)]) + seq)
        msg_file = tmp / "msg.txt"
        msg_file.write_bytes(f"{parts[0]}.{parts[1]}".encode("ascii"))
        verify = subprocess.run(
            ["openssl", "dgst", "-sha256", "-verify", str(pub), "-signature", str(sig_file), str(msg_file)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "Verified OK" in verify.stdout
        print("[self-test] ES256 JWT + P1363 signature Verified OK", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build, sign, and upload Tico iOS to TestFlight")
    parser.add_argument("--key-id", default=os.environ.get("IOS_ASC_KEY_ID") or os.environ.get("ASC_KEY_ID", ""))
    parser.add_argument(
        "--issuer-id", default=os.environ.get("IOS_ASC_ISSUER_ID") or os.environ.get("ASC_ISSUER_ID", "")
    )
    parser.add_argument("--build-number", type=int, default=0, help="Override build number (default: ASC highest + 1)")
    parser.add_argument("--skip-tests", action="store_true", help="Skip swift test in ios/TicoCore")
    parser.add_argument("--dry-run", action="store_true", help="Archive, sign, and verify IPA without uploading")
    parser.add_argument("--wait", action="store_true", help="Wait for Apple TestFlight processingState=VALID")
    parser.add_argument("--self-test", action="store_true", help="Run offline JWT signing self-test and exit")
    args = parser.parse_args()

    if args.self_test:
        self_test()
        return 0

    if not args.key_id or not args.issuer_id:
        print("ERROR: Set IOS_ASC_KEY_ID and IOS_ASC_ISSUER_ID (or pass --key-id and --issuer-id).", file=sys.stderr)
        return 1

    if not args.skip_tests:
        run_cmd(["swift", "test", "--package-path", str(IOS_DIR / "TicoCore")])

    with asc_key_file(args.key_id) as key_path, signing_keychain(TEAM_ID) as (identity_sha, cert_serial, kc_path):
        client = ASCClient(args.key_id, args.issuer_id, key_path)
        app = find_app(client, APP_BUNDLE_ID)
        app_id = str(app["id"])
        app_name = str(app["attributes"]["name"])
        cert_id = find_asc_certificate_id(client, cert_serial)
        profiles = ensure_app_store_profiles(client, cert_id)
        build_num = args.build_number if args.build_number > 0 else next_build_number(client, app_id)
        print(f"[ok] App '{app_name}' (id={app_id}), cert_id={cert_id}, build={build_num}", flush=True)

        with tempfile.TemporaryDirectory(prefix="tico-ios-release-") as td:
            work = Path(td)
            archive_path = work / f"Tico-b{build_num}.xcarchive"
            export_dir = work / f"export-b{build_num}"

            # Archive unsigned so project.pbxproj stays on Automatic signing; codesign + exportArchive apply the
            # App Store profiles and entitlements deterministically without Xcode account sessions.
            run_cmd(
                [
                    "xcodebuild",
                    "-project",
                    str(IOS_DIR / "Tico.xcodeproj"),
                    "-scheme",
                    "Tico",
                    "-configuration",
                    "Release",
                    "-destination",
                    "generic/platform=iOS",
                    "-archivePath",
                    str(archive_path),
                    f"CURRENT_PROJECT_VERSION={build_num}",
                    "CODE_SIGNING_ALLOWED=NO",
                    "archive",
                ],
                quiet=True,
            )

            app_bundle = archive_path / "Products/Applications/Tico.app"
            widget_bundle = app_bundle / "PlugIns/TicoWidgets.appex"
            prof_dir = Path.home() / "Library/Developer/Xcode/UserData/Provisioning Profiles"

            shutil.copy2(
                prof_dir / f"{profiles[WIDGET_BUNDLE_ID]['uuid']}.mobileprovision",
                widget_bundle / "embedded.mobileprovision",
            )
            shutil.copy2(
                prof_dir / f"{profiles[APP_BUNDLE_ID]['uuid']}.mobileprovision",
                app_bundle / "embedded.mobileprovision",
            )

            widget_ent = work / "TicoWidgets-full.entitlements"
            app_ent = work / "Tico-full.entitlements"
            make_full_entitlements(IOS_DIR / "Config/TicoWidgets.entitlements", WIDGET_BUNDLE_ID, widget_ent)
            make_full_entitlements(IOS_DIR / "Config/Tico.entitlements", APP_BUNDLE_ID, app_ent)

            kc_flags = ["--keychain", str(kc_path)] if kc_path is not None else []
            for fw in sorted((app_bundle / "Frameworks").glob("*.framework")):
                run_cmd(["codesign", "--force", "--sign", identity_sha, *kc_flags, "--timestamp=none", str(fw)])
            run_cmd(
                [
                    "codesign",
                    "--force",
                    "--sign",
                    identity_sha,
                    *kc_flags,
                    "--entitlements",
                    str(widget_ent),
                    "--timestamp=none",
                    str(widget_bundle),
                ]
            )
            run_cmd(
                [
                    "codesign",
                    "--force",
                    "--sign",
                    identity_sha,
                    *kc_flags,
                    "--entitlements",
                    str(app_ent),
                    "--timestamp=none",
                    str(app_bundle),
                ]
            )

            info_plist = archive_path / "Info.plist"
            with info_plist.open("rb") as fp:
                arc_info = plistlib.load(fp)
            arc_info.setdefault("ApplicationProperties", {})
            arc_info["ApplicationProperties"]["SigningIdentity"] = f"Apple Distribution: Tidy Services Inc ({TEAM_ID})"
            with info_plist.open("wb") as fp:
                plistlib.dump(arc_info, fp)

            export_plist = work / "ExportOptions.plist"
            with export_plist.open("wb") as fp:
                plistlib.dump(
                    {
                        "method": "app-store-connect",
                        "destination": "export",
                        "signingStyle": "manual",
                        "signingCertificate": identity_sha,
                        "teamID": TEAM_ID,
                        "uploadSymbols": True,
                        "manageAppVersionAndBuildNumber": False,
                        "provisioningProfiles": {
                            APP_BUNDLE_ID: profiles[APP_BUNDLE_ID]["name"],
                            WIDGET_BUNDLE_ID: profiles[WIDGET_BUNDLE_ID]["name"],
                        },
                    },
                    fp,
                )

            run_cmd(
                [
                    "xcodebuild",
                    "-exportArchive",
                    "-archivePath",
                    str(archive_path),
                    "-exportPath",
                    str(export_dir),
                    "-exportOptionsPlist",
                    str(export_plist),
                ]
            )

            ipas = list(export_dir.glob("*.ipa"))
            if not ipas:
                raise RuntimeError(f"No .ipa produced in {export_dir}")
            ipa = ipas[0]

            verify_dir = work / "verify"
            run_cmd(["unzip", "-q", str(ipa), "-d", str(verify_dir)])
            ex_app = verify_dir / "Payload/Tico.app"
            ex_wid = ex_app / "PlugIns/TicoWidgets.appex"
            run_cmd(["codesign", "--verify", "--deep", "--strict", str(ex_app)])
            app_ents = subprocess.run(
                ["codesign", "-d", "--entitlements", ":-", str(ex_app)], capture_output=True, text=True, check=True
            ).stdout
            wid_ents = subprocess.run(
                ["codesign", "-d", "--entitlements", ":-", str(ex_wid)], capture_output=True, text=True, check=True
            ).stdout
            if "group.team.tico.ios" not in app_ents or "webcredentials:app.tico.dev" not in app_ents:
                raise RuntimeError("Exported Tico.app is missing required App Group or webcredentials entitlements")
            if "group.team.tico.ios" not in wid_ents:
                raise RuntimeError("Exported TicoWidgets.appex is missing required App Group entitlement")
            print(f"[ok] Verified signed IPA: {ipa.name} ({ipa.stat().st_size} bytes)", flush=True)

            if args.dry_run:
                print(f"[dry-run] Skipping TestFlight upload for build {build_num}.", flush=True)
                return 0

            run_cmd(
                [
                    "xcrun",
                    "altool",
                    "--upload-app",
                    "--type",
                    "ios",
                    "--file",
                    str(ipa),
                    "--apiKey",
                    args.key_id,
                    "--apiIssuer",
                    args.issuer_id,
                ]
            )
            print(
                f"[ok] Uploaded Tico iOS build {build_num} to TestFlight (Tico Internal receives it automatically).",
                flush=True,
            )

            if args.wait:
                wait_for_build(client, app_id, build_num)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
