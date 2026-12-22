# syntax=docker/dockerfile:1
# Three images from one file, chosen with --target:
#   server   ghcr.io/ticoteam/tico          the API and web app, plus Litestream. It runs no bots.
#   runner   ghcr.io/ticoteam/tico-runner   what a bot needs: git, gh, node, python, build tools, and the system
#            libraries a Playwright Chromium needs (bots install the browser itself); Debian's Chromium for
#            website tools (the runner's own browser, runner-rs/src/browser/launch.rs). No model CLIs:
#            the runner installs the ones the company's providers need into its volume (docs/harnesses.md).
#   updater  ghcr.io/ticoteam/tico-updater  the one-click updater (compose service `updater`).
# Tool versions and sha256 digests come from docker/versions.env, so the server and runner
# images pin the same things.
# Health checks probe every 2 seconds while a container starts (Docker 25+), so an update sees it healthy at once.
# Layer order is for release speed: system packages, tools and the venv come first, then the source tree, and the Rust
# binary (stamped with the release's version, so new in every release) last, so a release that changes only source
# rebuilds two small layers per image. The server and runner images are two stages each: everything but the binary
# (server-without-binary, runner-without-binary), which Release validation builds while the binaries compile (ci.yml
# images), then the binary and the image's settings.
# The Rust runner and screen relay are compiled here by default. Release validation instead passes the static
# binaries it built and tests (NATIVE=prebuilt, with dist/native/amd64/ and dist/native/arm64/ in the context), so a
# release ships exactly the binaries its gate ran.
ARG NATIVE=compiled
# The previous release's server image (ghcr.io/ticoteam/tico:vX.Y.Z), whose page files this build carries forward
# (scripts/carry_web_assets.py). Any other build carries nothing.
ARG PREVIOUS_RELEASE=no-previous-release
ARG PYTHON_IMAGE=python:3.15.2-slim-trixie@sha256:65a65fc7b30b06cb6df4930fd4650697cb23f4c2698ab81fc87e4b031bc36928

FROM ${PYTHON_IMAGE} AS download
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl xz-utils \
    && rm -rf /var/lib/apt/lists/*
COPY docker/versions.env /tmp/versions.env
COPY docker/fetch-tool.sh /usr/local/bin/fetch-tool

# SQLite at SQLITE_VERSION (docker/versions.env), built from the amalgamation: Debian trixie ships 3.46.1.
FROM download AS sqlite
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
COPY docker/sqlite.sh /usr/local/bin/tico-sqlite
RUN tico-sqlite build /out

# What every image below starts from: the Python image with that SQLite in place of Debian's, checked here (the
# build fails unless Python's sqlite3 reports it), and libyaml for PyYAML's C loader (backend/onboarding.py).
FROM ${PYTHON_IMAGE} AS python
RUN apt-get update && apt-get install -y --no-install-recommends libyaml-0-2 \
    && rm -rf /var/lib/apt/lists/*
RUN --mount=type=bind,from=sqlite,source=/out,target=/tmp/sqlite \
    --mount=type=bind,source=docker/versions.env,target=/tmp/versions.env \
    --mount=type=bind,source=docker/sqlite.sh,target=/tmp/sqlite.sh \
    sh /tmp/sqlite.sh install /tmp/sqlite

# The server's Python: PYTHON_IMAGE's own CPython release built free-threaded (no GIL), so request threads run Python
# at once instead of queueing for one lock. The source is python.org's tarball, refused unless it matches the digest the
# pinned image names (its PYTHON_VERSION and PYTHON_SHA256), so PYTHON_IMAGE stays the one pin and this layer is
# rebuilt only when it changes. uv's prebuilt free-threaded Pythons compile SQLite into the interpreter, where
# docker/sqlite.sh cannot replace it; this one links Debian's libsqlite3.so.0, as the official image does. The runner and
# updater keep the standard build: bots install packages that may not support free threading.
FROM ${PYTHON_IMAGE} AS python-ft-build
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl xz-utils gcc make libc6-dev \
      libbz2-dev libffi-dev libgdbm-compat-dev libgdbm-dev liblzma-dev libmpdec-dev libncursesw5-dev libreadline-dev \
      libsqlite3-dev libssl-dev libzstd-dev uuid-dev zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*
# DESTDIR keeps the build apart from the standard Python this stage starts with. Debug symbols go, as the official image
# drops them (about 50 MB); the dynamic symbols py-spy reads stay. The source goes in the layer that unpacked it.
RUN curl -fsSL --retry 3 -o /tmp/python.tar.xz \
      "https://www.python.org/ftp/python/$PYTHON_VERSION/Python-$PYTHON_VERSION.tar.xz" \
    && echo "$PYTHON_SHA256  /tmp/python.tar.xz" | sha256sum -c - \
    && mkdir /tmp/src && tar -xJf /tmp/python.tar.xz -C /tmp/src --strip-components=1 && cd /tmp/src \
    && ./configure --prefix=/usr/local --disable-gil --enable-shared --enable-optimizations --with-lto \
      --enable-loadable-sqlite-extensions --enable-option-checking=fatal --with-ensurepip --without-static-libpython \
    && make -j"$(nproc)" && make install DESTDIR=/out \
    && find /out/usr/local -depth -type d \( -name test -o -name tests -o -name idle_test \) -exec rm -rf '{}' + \
    && for name in pip3 pydoc3 python3 python3-config; do ln -sT "$name" "/out/usr/local/bin/$(echo "$name" | tr -d 3)"; done \
    && find /out/usr/local -type f \( -name '*.so*' -o -name 'python3.*t' \) -exec strip --strip-unneeded '{}' + \
    && rm -rf /tmp/src /tmp/python.tar.xz

FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS python-ft
ENV LANG=C.UTF-8
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates netbase tzdata \
      libbz2-1.0 libffi8 libgdbm-compat4t64 libgdbm6t64 libmpdec4 libncursesw6 libreadline8t64 libsqlite3-0 libssl3t64 \
      libuuid1 libzstd1 libyaml-0-2 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=python-ft-build /out/usr/local /usr/local
# Every library the build links is here, the standard image's optional modules import, and the GIL is off.
RUN ldconfig && ! find /usr/local -name '*.so*' -type f -exec ldd '{}' + 2>/dev/null | grep 'not found' \
    && python -c "import sys, sysconfig, _bz2, _ctypes, _dbm, _decimal, _gdbm, _lzma, _sqlite3, _ssl, _uuid, _zstd, readline; \
      assert sysconfig.get_config_var('Py_GIL_DISABLED') == 1 and not sys._is_gil_enabled()"
RUN --mount=type=bind,from=sqlite,source=/out,target=/tmp/sqlite \
    --mount=type=bind,source=docker/versions.env,target=/tmp/versions.env \
    --mount=type=bind,source=docker/sqlite.sh,target=/tmp/sqlite.sh \
    sh /tmp/sqlite.sh install /tmp/sqlite

FROM download AS litestream
RUN fetch-tool litestream /out

FROM download AS node
RUN fetch-tool node /opt/node

FROM download AS no-previous-release
RUN mkdir -p /opt/tico
FROM ${PREVIOUS_RELEASE} AS previous-release

# The web app at / (web/, served by backend/web_routes.py): its own lock, built by Vite into build/web. The server image
# has no Node, so only build/web goes on from here.
FROM node AS web-build
ENV PATH=/opt/node/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY web ./
RUN npm run build

# A tab opened on the previous release still finds that release's page files: they are carried forward for
# KEEP_DAYS after the last release that built them (scripts/carry_web_assets.py), into the server image only, as
# their own layer. /opt/tico is mounted, not its build/web, so a previous release without one carries nothing.
FROM download AS carried
COPY scripts/carry_web_assets.py /src/carry_web_assets.py
COPY --from=web-build /src/build/web /src/build/web
RUN --mount=type=bind,from=previous-release,source=/opt/tico,target=/previous \
    python3 /src/carry_web_assets.py /previous/build/web /src/build/web --out /out

# Export matching maps only for the release uploader. The image copies the original build.
FROM web-build AS web-with-sourcemaps
RUN npm run build -- --sourcemap hidden --outDir /tmp/web-sourcemaps \
    && diff -qr -x '*.map' /src/build/web /tmp/web-sourcemaps

FROM scratch AS web-sourcemaps
COPY --from=web-with-sourcemaps /tmp/web-sourcemaps/assets/ /

FROM download AS gh
RUN fetch-tool gh /out

FROM ghcr.io/astral-sh/uv:0.13.9@sha256:d3b601f0c7b118bc1753febf7c41cc80981df678445e0254284eecf84db79a7d AS uv

# The Python dependencies, kept apart from the source so a source change reuses this layer. uv installs the same
# pinned requirements as pip, about ten times faster; it is only mounted here, so no image ships it.
FROM python AS venv
# A compiler and libyaml headers for any package without a wheel for this Python (PyYAML 6.0.3 on 3.15); this
# stage is not shipped, only its venv.
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev libyaml-dev \
    && rm -rf /var/lib/apt/lists/*
RUN python -m venv /opt/tico/.venv
COPY backend/requirements.txt /tmp/requirements.txt
RUN --mount=type=bind,from=uv,source=/uv,target=/usr/local/bin/uv \
    uv pip install --python /opt/tico/.venv/bin/python --no-cache --compile-bytecode -r /tmp/requirements.txt \
    && chmod -R go-w,go+rX /opt/tico/.venv

# The server's venv, on the free-threaded Python. psycopg's binary extra has no free-threaded wheel and only the CLI's
# Postgres queries (clients/dbquery.py, in the runner) use it, so the server installs psycopg alone. A C extension that
# does not declare free-threading support turns the GIL back on when it is imported, so the build imports every one in
# the venv and fails if any does.
FROM python-ft AS venv-ft
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev libyaml-dev \
    && rm -rf /var/lib/apt/lists/*
RUN python -m venv /opt/tico/.venv
COPY backend/requirements.txt /tmp/requirements.txt
RUN --mount=type=bind,from=uv,source=/uv,target=/usr/local/bin/uv \
    grep -q '^psycopg\[binary\]==' /tmp/requirements.txt && grep -q '^psycopg-binary==' /tmp/requirements.txt \
    && sed -i -e 's/^psycopg\[binary\]==/psycopg==/' -e '/^psycopg-binary==/d' /tmp/requirements.txt \
    && uv pip install --python /opt/tico/.venv/bin/python --no-cache --compile-bytecode -r /tmp/requirements.txt \
    && chmod -R go-w,go+rX /opt/tico/.venv
RUN /opt/tico/.venv/bin/python - <<'PY'
import importlib, importlib.machinery, pathlib, sys, sysconfig

site = pathlib.Path(sysconfig.get_path("purelib"))
tagged = [s for s in importlib.machinery.EXTENSION_SUFFIXES if s != ".so"]
modules = sorted(
    ".".join((*path.relative_to(site).parts[:-1], path.name[: -len(suffix)]))
    for path in site.rglob("*.so")
    for suffix in tagged
    if path.name.endswith(suffix)
)
unloadable = []
for name in modules:
    try:
        importlib.import_module(name)
    except ImportError as e:  # an optional dependency the image leaves out (PIL._imagingtk needs Tk): it never loads
        unloadable.append(f"{name} ({e})")
    if sys._is_gil_enabled():
        raise SystemExit(f"{name} turns the GIL back on: it needs a release that supports free threading")
print(f"{len(modules) - len(unloadable)} extension modules import with the GIL off; not importable here: {unloadable}")
PY

FROM docker:cli@sha256:018edbc908e08fcc9dbf029c812c34251e9b4719e6f71ca0e5eae2a987d014ca AS dockercli

FROM python AS updater
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=dockercli /usr/local/libexec/docker/cli-plugins/docker-compose /usr/local/lib/docker/cli-plugins/docker-compose
COPY LICENSE NOTICE /usr/share/doc/tico/
COPY docker/updater.py /usr/local/bin/tico-updater
COPY docker/runner-memory.sh /usr/local/bin/tico-runner-memory
ARG TICO_VERSION=dev
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
LABEL org.opencontainers.image.version=${TICO_VERSION} \
      org.opencontainers.image.source=https://github.com/ticoteam/tico \
      org.opencontainers.image.licenses=Apache-2.0
EXPOSE 8080
CMD ["python", "/usr/local/bin/tico-updater"]

# What both the server and the runner run: this source tree, checked against the shared venv. The two images
# copy it after their system packages, so those layers stay cached across releases.
FROM python AS source
ARG TICO_VERSION=dev
ARG TICO_COMMIT
ARG TICO_REPOSITORY
WORKDIR /opt/tico
# dist/ holds only Release validation's prebuilt binaries (runner-bin-prebuilt reads them), never source: left out,
# this stage does not wait for them. web/ is the web app's source, built by web-build into build/web (copied below);
# without it backend/web_build.py serves that build as it is.
COPY --exclude=dist --exclude=web . /opt/tico
COPY --from=web-build /src/build/web /opt/tico/build/web
# Deployed task completion needs the source commit, not just the version label.
RUN python - <<'PY'
import json
import os
import re
import sys
from pathlib import Path

commit = os.environ.get("TICO_COMMIT", "")
repository = os.environ.get("TICO_REPOSITORY", "")
if os.environ.get("TICO_VERSION", "dev") != "dev" or commit or repository:
    if not re.fullmatch(r"[0-9a-f]{40}", commit) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repository):
        raise SystemExit("Image provenance requires TICO_COMMIT (full SHA) and TICO_REPOSITORY (owner/repo)")
# The shipped code's hash: files copied over a release image later show as modified (backend/flight.py).
sys.path.insert(0, ".")
from backend.code_hash import digest
Path("release-manifest.json").write_text(json.dumps({"commit": commit, "repository": repository,
                                                     "code": digest(".")}) + "\n")
PY
RUN chmod -R go-w,go+rX /opt/tico
# The venv is only mounted here, so this stage's /opt/tico holds the source alone.
RUN --mount=type=bind,from=venv,source=/opt/tico/.venv,target=/opt/tico/.venv \
    .venv/bin/python -c 'import backend.app, runner_support.close_calls, runner_support.importers.service, runner_support.engine, clients.environments, yaml; yaml.CSafeLoader' \
    && test -f build/web/index.html && test -f build/web/sw.js \
    && test ! -e web && test ! -e backend/tests && test ! -e desktop \
    && .venv/bin/python -m compileall -q backend runner_support clients

# The Rust runner (runner-rs/), built on the same Debian release as the runner image so it
# links against the same glibc. Only its sources are copied, so a change elsewhere reuses this layer.
FROM rust:1.99.1-slim-trixie@sha256:f6c4a35d21dbb3c89d7a8d056c193e94fc09037f2b58dd858b09c39a47dd02d7 AS runner-bin-compiled
# The release this binary reports (runner-rs/build.rs). A release build must say its own version: checked below.
ARG TICO_VERSION=dev
WORKDIR /src/runner-rs
COPY runner-rs/Cargo.toml runner-rs/Cargo.lock runner-rs/build.rs ./
COPY runner-rs/src ./src
# The harness manifests are compiled in (harness_tools.rs BUILT_IN) and are part of the source fingerprint
# (build.rs, `tico-runner --build-id`).
COPY runner-rs/harnesses ./harnesses
RUN cargo build --release --locked && install -D -m 0755 target/release/tico-runner /out/tico-runner \
    && { [ "$TICO_VERSION" = dev ] || [ "$(/out/tico-runner --release)" = "${TICO_VERSION#v}" ]; }

FROM scratch AS runner-bin-prebuilt
ARG TARGETARCH
COPY --chmod=0755 dist/native/${TARGETARCH}/tico-runner /out/tico-runner

FROM runner-bin-${NATIVE} AS runner-bin

FROM python AS runner-without-binary
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates git curl openssh-client build-essential ripgrep jq procps \
      libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 libcairo2 libcups2t64 libdbus-1-3 libdrm2 libgbm1 \
      libglib2.0-0t64 libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 libxdamage1 libxext6 \
      libxfixes3 libxkbcommon0 libxrandr2 libfontconfig1 fonts-liberation \
      ffmpeg fonts-noto-core fonts-noto-color-emoji \
      xvfb x11vnc matchbox-window-manager \
      chromium \
    && mkdir -p /tmp/.X11-unix && chmod 1777 /tmp/.X11-unix \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10002 ticorun \
    && useradd --uid 10002 --gid ticorun --home-dir /home/runner --no-create-home --shell /bin/bash ticorun \
    && useradd --uid 10003 --gid ticorun --home-dir /home/runner --no-create-home --shell /bin/bash bot \
    && for slot in $(seq 0 63); do \
         useradd --uid "$((10100 + slot))" --gid ticorun --home-dir /home/runner --no-create-home \
           --shell /usr/sbin/nologin "tico-turn-$(printf '%03d' "$slot")"; \
       done
# The SQLite check again, after this image's own apt installs.
RUN --mount=type=bind,source=docker/versions.env,target=/tmp/versions.env \
    --mount=type=bind,source=docker/sqlite.sh,target=/tmp/sqlite.sh \
    sh /tmp/sqlite.sh check
COPY --from=node /opt/node /opt/node
COPY --from=gh /out/gh /usr/local/bin/gh
# node and npm are here for the runner's own installs of model CLIs (runner-rs/src/harness_tools.rs).
RUN ln -s /opt/node/bin/node /opt/node/bin/npm /opt/node/bin/npx /usr/local/bin/
COPY docker/runner-entrypoint.sh /usr/local/bin/tico-runner-entrypoint
COPY docker/gitconfig /etc/gitconfig
COPY docker/profile-turn.sh /etc/profile.d/tico-turn.sh
# Two users share /home/runner (SECURITY.md, runner_support/isolation.py). The supervisor stays `ticorun` (10002,
# what every earlier image ran as, so runner.json, state-* and tools/ keep their owner and an older image
# can still start on the volume). Every process that runs bot code is `bot` (10003), in the same group so
# the workspace and model logins work for both, but with no access to the supervisor's 0600/0700 files.
# Started as root with the capabilities of docker/runner.compose.yaml, the entrypoint migrates the volume
# once and re-executes itself as ticorun with those capabilities as ambient ones; without them (a bare
# `docker run`, an older compose file) the image runs as `ticorun` alone, as before. A named volume copies
# the ownership of the directory it first covers, so a new volume starts single-user and is migrated.
RUN chmod 0755 /usr/local/bin/tico-runner-entrypoint \
    && install -d -m 0700 -o ticorun -g ticorun /home/runner /home/runner/workspace /home/runner/workspace/secrets
COPY --from=venv /opt/tico/.venv /opt/tico/.venv
COPY --from=source /opt/tico /opt/tico
WORKDIR /opt/tico

FROM runner-without-binary AS runner
# The runner (TICO_RUNNER_BIN): docker/runner-entrypoint.sh enrolls with it and execs it.
COPY --from=runner-bin /out/tico-runner /usr/local/bin/tico-runner
ARG TICO_VERSION=dev
# The tools directory is in the volume, so installed model CLIs survive a restart or a new image. It is
# last on PATH, so `docker exec` shells find the CLIs the runner installed.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TICO_VERSION=${TICO_VERSION} TICO_RELEASE=${TICO_VERSION} \
    GIT_TERMINAL_PROMPT=0 DISABLE_AUTOUPDATER=1 HOME=/home/runner TICO_TOOLS_DIR=/home/runner/tools TICO_RUNNER_BIN=/usr/local/bin/tico-runner \
    PATH=/opt/tico/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/home/runner/tools/bin
LABEL org.opencontainers.image.version=${TICO_VERSION} \
      org.opencontainers.image.source=https://github.com/ticoteam/tico \
      org.opencontainers.image.licenses=Apache-2.0
USER 10002:10002
VOLUME /home/runner
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --start-interval=2s --retries=3 CMD pgrep -f '(python -m runner_support|tico-runner) .* run$' >/dev/null
ENTRYPOINT ["tico-runner-entrypoint"]
CMD ["run"]

FROM rust:1.99.1-slim-trixie@sha256:f6c4a35d21dbb3c89d7a8d056c193e94fc09037f2b58dd858b09c39a47dd02d7 AS screen-bin-compiled
WORKDIR /src/relay-rs
COPY relay-rs/Cargo.toml relay-rs/Cargo.lock relay-rs/build.rs ./
COPY relay-rs/src ./src
RUN cargo build --release --locked && install -D -m 0755 target/release/tico-screen-relay /out/tico-screen-relay

FROM scratch AS screen-bin-prebuilt
ARG TARGETARCH
COPY --chmod=0755 dist/native/${TARGETARCH}/tico-screen-relay /out/tico-screen-relay

FROM screen-bin-${NATIVE} AS screen-bin

FROM python-ft AS server-without-binary
# poppler-utils (+34 MiB) draws a PDF's first page for its preview, under backend/limited.py's limits. ffmpeg (+409 MiB,
# three times this image) stays out: a video shows without a poster unless one is supplied or a custom image adds it.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl poppler-utils \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 tico \
    && useradd --uid 10001 --gid tico --home-dir /data --no-create-home --shell /usr/sbin/nologin tico
# The SQLite check again, after this image's own apt installs.
RUN --mount=type=bind,source=docker/versions.env,target=/tmp/versions.env \
    --mount=type=bind,source=docker/sqlite.sh,target=/tmp/sqlite.sh \
    sh /tmp/sqlite.sh check
COPY --from=litestream /out/litestream /usr/local/bin/litestream
COPY docker/entrypoint.sh /usr/local/bin/tico-entrypoint
# A named volume copies the ownership of the directory it first covers.
RUN chmod 0755 /usr/local/bin/tico-entrypoint \
    && install -d -m 0700 -o tico -g tico /data /control /backups \
    && install -d -m 0755 -o tico -g tico /tunnel /caddy-generated
COPY --from=venv-ft /opt/tico/.venv /opt/tico/.venv
COPY --from=source /opt/tico /opt/tico
# The app imports on the free-threaded venv with the GIL still off (the server refuses to start otherwise: backend/server.py).
RUN cd /opt/tico && .venv/bin/python -c "import sys, backend.app, selectolax.lexbor, yaml; yaml.CSafeLoader; assert not sys._is_gil_enabled(), 'backend.app turns the GIL on'"
COPY --from=carried /out/ /opt/tico/build/web/
# The carried files are served code too: the manifest's hash (backend/code_hash.py) covers them, or every server image
# would report itself `modified` (backend/flight.py).
RUN cd /opt/tico && python - <<'PY'
import json
import sys
from pathlib import Path

sys.path.insert(0, ".")
from backend.code_hash import digest
manifest = Path("release-manifest.json")
manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "code": digest(".")}) + "\n")
PY
WORKDIR /opt/tico

FROM server-without-binary AS server
COPY --from=screen-bin /out/tico-screen-relay /usr/local/bin/tico-screen-relay
ARG TICO_VERSION=dev
# The commit is also in release-manifest.json, which the flight recorder checks against the release tag (backend/flight.py).
ARG TICO_COMMIT
ENV PATH=/opt/tico/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TICO_VERSION=${TICO_VERSION} TICO_RELEASE=${TICO_VERSION}
# Free-threaded Python defaults thread_inherit_context=1; disable it so pooled executor workers start with a clean
# context (matching standard Python) and never carry a prior request's ContextVars (e.g. H.VIA) into run_in_executor.
ENV PYTHON_THREAD_INHERIT_CONTEXT=0
# Threaded Python on a small host: glibc's per-thread malloc arenas fragmented until a 3.8 GB host was OOM-killed.
ENV MALLOC_ARENA_MAX=2
LABEL org.opencontainers.image.version=${TICO_VERSION} \
      org.opencontainers.image.revision=${TICO_COMMIT} \
      org.opencontainers.image.source=https://github.com/ticoteam/tico \
      org.opencontainers.image.licenses=Apache-2.0
EXPOSE 8765
USER 10001:10001
HEALTHCHECK --interval=15s --timeout=5s --start-period=240s --start-interval=2s --retries=4 CMD curl -fsS --max-time 4 http://127.0.0.1:8765/healthz >/dev/null
ENTRYPOINT ["tico-entrypoint"]
CMD ["server"]
