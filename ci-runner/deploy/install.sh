#!/usr/bin/env bash
# Installs or updates the CI pool's controller from one commit of ticoteam/tico, on Ubuntu, as root: `install.sh COMMIT`.
# It checks the new version before that replaces the old one, then restarts the services. Running jobs go on.
# Each folder in /etc/tico-ci is one company (README.md). To go back, install the commit from before.
# It deletes nothing: a version is about 100 MB in /opt/tico-ci/versions.
set -euo pipefail
commit=${1:-}
[[ $commit =~ ^[0-9a-f]{40}$ ]] || { echo "give a full commit SHA" >&2; exit 2; }
umask 022
top=/opt/tico-ci
export HOME=/root UV_PYTHON_INSTALL_DIR=$top/python DEBIAN_FRONTEND=noninteractive
if ! command -v git >/dev/null || ! command -v jq >/dev/null; then
  apt-get update -q >/dev/null
  apt-get install -yq git jq >/dev/null
fi
mkdir -p "$top/tools" "$top/versions"
src=$(mktemp -d)
new=$(mktemp -d "$top/versions/${commit:0:10}-XXXX")
chmod 0755 "$new"

git -C "$src" init -q
git -C "$src" fetch -q --depth 1 https://github.com/ticoteam/tico.git "$commit"
git -C "$src" checkout -q FETCH_HEAD

# The versions that go.mod and the Dockerfile name. Each download is checked against its publisher's checksum.
go=$(awk '$1 == "go" { print $2 }' "$src/ci-runner/go.mod")
if [ ! -x "$top/tools/go-$go/bin/go" ]; then
  file=go$go.linux-$(dpkg --print-architecture).tar.gz
  sum=$(curl -fsSL 'https://go.dev/dl/?mode=json&include=all' |
    jq -r --arg file "$file" '.[].files[] | select(.filename == $file) | .sha256')
  curl -fsSL -o "$src/$file" "https://go.dev/dl/$file"
  echo "$sum  $src/$file" | sha256sum -c --quiet
  tar -xzf "$src/$file" -C "$src"
  mv "$src/go" "$top/tools/go-$go"
fi
uv=$(sed -n 's|^FROM ghcr.io/astral-sh/uv:\([0-9.]*\)@.*|\1|p' "$src/Dockerfile")
if [ ! -x "$top/tools/uv-$uv" ]; then
  name=uv-$(uname -m)-unknown-linux-gnu
  for file in "$name.tar.gz" "$name.tar.gz.sha256"; do
    curl -fsSL -o "$src/$file" "https://github.com/astral-sh/uv/releases/download/$uv/$file"
  done
  (cd "$src" && sha256sum -c --quiet "$name.tar.gz.sha256" && tar -xzf "$name.tar.gz")
  install -m 0755 "$src/$name/uv" "$top/tools/uv-$uv"
fi

(cd "$src/ci-runner" &&
  GOTOOLCHAIN=local CGO_ENABLED=0 "$top/tools/go-$go/bin/go" build -trimpath -o "$new/ci-runner" .)

# The Dockerfile's Python without its last number: uv can be some days behind.
python=$(sed -n 's/^ARG PYTHON_IMAGE=python:\([0-9]*\.[0-9]*\)\..*/\1/p' "$src/Dockerfile")
"$top/tools/uv-$uv" venv -q --managed-python --python "$python" "$new/venv"
export VIRTUAL_ENV=$new/venv
# Only what the compute service uses, at the versions in backend/requirements.txt.
packages='annotated-types|boto3|botocore|jmespath|pydantic|pydantic-core|python-dateutil|s3transfer|six'
packages+='|typing-extensions|typing-inspection|tzdata|urllib3'
grep -E "^($packages)==" "$src/backend/requirements.txt" >"$src/needed.txt"
"$top/tools/uv-$uv" pip install -q --no-deps -r "$src/needed.txt"
"$top/tools/uv-$uv" pip check -q
cp -r "$src/backend" "$new/backend"
health=$src/ci-runner/deploy/health.py  # a commit from before it has none
if [ -e "$health" ]; then cp "$health" "$new/"; fi

cd "$new"
venv/bin/python -c 'import boto3, backend.compute_main'
for settings in /etc/tico-ci/*/compute.json; do
  venv/bin/python -c 'import sys; from backend.compute_main import read; read(open(sys.argv[1]).read())' "$settings"
done

ln -sfn "$new" "$top/next"
mv -T "$top/next" "$top/now"
find "$src/ci-runner/deploy" \( -name '*.service' -o -name '*.timer' \) -exec cp {} /etc/systemd/system/ \;
systemctl daemon-reload
chmod 0755 /etc/tico-ci  # each folder in it is private to its company
for folder in /etc/tico-ci/*/; do
  name=$(basename "$folder")
  id "tico-ci-$name" >/dev/null 2>&1 || useradd --system --shell /usr/sbin/nologin "tico-ci-$name"
  chown -R "tico-ci-$name:" "$folder"
  chmod -R u=rwX,go= "$folder"
  systemctl enable -q "tico-ci-compute@$name" "tico-ci-listener@$name"
  systemctl restart "tico-ci-compute@$name" "tico-ci-listener@$name"
done
if [ -e "$new/health.py" ]; then  # README.md, Watch it
  id tico-ci-health >/dev/null 2>&1 || useradd --system --shell /usr/sbin/nologin tico-ci-health
  systemctl enable -q --now tico-ci-health.timer
elif systemctl cat tico-ci-health.timer >/dev/null 2>&1; then
  systemctl disable -q --now tico-ci-health.timer
  echo "this version does not report its health: the alarm tico-ci-services-down will go off" >&2
fi
sleep 20
if systemctl list-units --plain --no-legend 'tico-ci-*@*' | grep -v ' running '; then
  echo "installed $commit, but these are not running: see journalctl -u NAME" >&2
  exit 1
fi
echo "installed $commit, and every service is running"
