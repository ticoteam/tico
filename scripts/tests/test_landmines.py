"""scripts/landmines.py: each rule finds its bad case and not its good one, and the counts only go down."""

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import landmines  # noqa: E402

PY = "backend/tests/test_thing.py"
UI = "ui/tests/thing.cts"


def hits(path, text):
    return {rule: len(lines) for rule, lines in landmines.hits_in(path, text, landmines.RULES).items()}


@pytest.mark.parametrize(
    ("rule", "path", "bad", "good"),
    [
        ("no-retry", PY, "@pytest.mark.flaky(reruns=3)\ndef test_x(): pass\n", "def test_x(): pass\n"),
        ("no-retry", "pytest.ini", "[pytest]\naddopts = --reruns 2\n", "[pytest]\naddopts = -q\n"),
        (
            "no-retry",
            "ui/playwright.config.ts",
            "export default {\n  retries: 2,\n};\n",
            "export default {\n  workers: 2,\n};\n",
        ),
        ("no-fixed-sleep-py", PY, "import time\ntime.sleep(0.5)\n", "import asyncio\nawait asyncio.sleep(0)\n"),
        ("no-fixed-sleep-py", PY, "await asyncio.sleep(1)\n", "assert done.wait(10), 'the worker never finished'\n"),
        ("no-fixed-wait-ui", UI, "await page.waitForTimeout(200);\n", "await until(() => drawn(), 'the row');\n"),
        ("no-fixed-wait-ui", UI, "await new Promise(r => setTimeout(r, 50));\n", "await page.waitForResponse(url);\n"),
        ("no-raised-timeout", UI, "await x.waitFor({timeout: 10000});\n", "await x.waitFor({timeout: t(5000)});\n"),
        ("no-raised-timeout", UI, "await x.waitFor({timeout: t(60000)});\n", "await x.waitFor({timeout: 500});\n"),
        ("no-unittest-mock", PY, "from unittest import mock\n", "from backend.tests.helpers import fake_github\n"),
        (
            "no-unittest-mock",
            PY,
            "with mock.patch.object(H, 'which', which):\n    pass\n",
            "monkeypatch.setattr(H, 'now', at)\n",
        ),
        ("no-unittest-mock", PY, "m = MagicMock()\n", "m = FakeGitHub()\n"),
        (
            "no-unittest-mock",
            PY,
            "with mock.patch.dict(os.environ, {}), mock.patch.object(H, 'run'):\n    pass\n",
            "with mock.patch.dict(os.environ, {'PATH': ''}):\n    pass\n",
        ),
        (
            "no-global-time-patch",
            PY,
            "monkeypatch.setattr(apps.time, 'sleep', lambda s: None)\n",
            "monkeypatch.setattr(store, '_sleep', lambda s: None)\n",
        ),
        ("no-global-time-patch", PY, "monkeypatch.setattr('clients.tico.time.sleep', f)\n", "x = 1\n"),
        (
            "no-global-time-patch",
            PY,
            "with mock.patch.object(H.time, 'time', lambda: 1):\n    pass\n",
            "with mock.patch.object(H, '_now', lambda: 1):\n    pass\n",
        ),
        (
            "no-global-time-patch",
            PY,
            "with mock.patch('clients.tico.time.monotonic'):\n    pass\n",
            "with time_machine.travel(0, tick=False):\n    pass\n",
        ),
        (
            "timing-assert",
            PY,
            "took = time.monotonic() - began\nassert took < 2.0\n",
            "while not done():\n    assert time.monotonic() < deadline, 'never done'\n",
        ),
        (
            "timing-assert",
            UI,
            "assert.ok(Date.now() - started < 500);\n",
            "assert.equal(draws, 1);\n",
        ),
        (
            "no-assigned-clock-seam",
            "backend/thing.py",
            "import time\n_clock = time.monotonic  # tests' clock\n",
            "import time\n\n\ndef _clock():\n    return time.monotonic()\n",
        ),
    ],
)
def test_each_rule_finds_its_bad_case_and_not_its_good_one(rule, path, bad, good):
    assert hits(path, bad).get(rule) == 1
    assert rule not in hits(path, good)


CORE = "backend/tasks.py"
ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("rule", "path", "bad", "good"),
    [
        (
            "no-runner-support-import",
            "clients/thing.py",
            "from runner_support.op import resolve_op_refs\n",
            '"""Runners fetch it per turn (runner_support/git_credentials.py)."""\nfrom . import op\n',
        ),
        (
            "no-runner-support-import",
            "backend/thing.py",
            "def f():\n    import runner_support.engine as engine\n",
            "def f():\n    import runner_rs_bridge\n",
        ),
        ("core-imports-app", CORE, "from .mail import send\n", "from .people import roster\n"),
        ("core-imports-app", CORE, "from .finance.reads import bills_email\n", "from .area_hooks import finance\n"),
        # finance.actions is Finance like the rest of it (A-3b deleted the one bridge): Core reaches it through a hook.
        ("core-imports-app", CORE, "from .finance import actions as FA\n", "from . import area_hooks\n"),
        ("core-imports-app", CORE, "from .finance.actions import run_hold\n", "from .area_hooks import finance_of\n"),
        ("core-imports-app", CORE, "from .mail_lib.parse import parts\n", "from .tasks_lib import parts\n"),
        ("core-imports-app", CORE, "from backend import calls\n", "from backend import pins\n"),
        ("core-imports-app", CORE, "import backend.slack_app\n", "import backend.slack\n"),
        ("core-imports-app", "backend/app.py", "from . import live_meetings\n", "from . import routing\n"),
        ("core-imports-app", "backend/entities/person.py", "from .. import bookkeeper\n", "from . import bookkeeper\n"),
    ],
)
def test_each_architecture_rule_finds_its_bad_case_and_not_its_good_one(rule, path, bad, good):
    assert hits(path, bad).get(rule) == 1
    assert rule not in hits(path, good)


HUB_SQL = "backend/migrations/20261201000000_thing.sql"
HUB_PY = "backend/migrations/20261201000000_thing.py"
APP = "backend/app.py"
ROUTES = "backend/thing_routes.py"


@pytest.mark.parametrize(
    ("path", "bad", "good"),
    [
        (HUB_SQL, "CREATE TABLE flight_events(id INTEGER PRIMARY KEY);\n", "DROP TABLE IF EXISTS flight_events;\n"),
        (HUB_SQL, 'create table if not exists "flight_sql"(n INTEGER);\n', "CREATE TABLE flights(id INTEGER);\n"),
        (HUB_SQL, "CREATE TEMP TABLE main.flight_db(bytes INTEGER);\n", "SELECT bytes FROM flight_db;\n"),
        (
            HUB_SQL,
            "ALTER TABLE flight_slow ADD COLUMN parts TEXT;\n",
            "ALTER TABLE tasks ADD COLUMN flight_note TEXT;\n",
        ),
        (HUB_SQL, "ALTER TABLE perf RENAME TO flight_requests;\n", "ALTER TABLE perf RENAME TO perf_old;\n"),
        (
            HUB_SQL,
            "CREATE INDEX flight_events_kind ON flight_events(kind);\n",
            "DROP INDEX IF EXISTS flight_events_kind;\n",
        ),
        (
            HUB_SQL,
            "CREATE TRIGGER t AFTER INSERT ON flight_web BEGIN SELECT 1; END;\n",
            "-- CREATE TABLE flight_web moved\n",
        ),
        (
            HUB_PY,
            'c.execute("CREATE TABLE flight_process(cpu REAL)")\n',
            'c.execute("DROP TABLE IF EXISTS flight_process")\n',
        ),
        (
            "backend/hubdb.py",
            'SQL = "ALTER TABLE flight_db ADD COLUMN x"\n',
            "# ALTER TABLE flight_db went to hub.flight.db\n",
        ),
        ("deploy/thing.sql", "CREATE TABLE flight_web(span INTEGER);\n", "CREATE TABLE web(span INTEGER);\n"),
        (HUB_SQL, 'CREATE TABLE "main"."flight_db"(x INTEGER);\n', 'CREATE TABLE "main"."db_flight"(x INTEGER);\n'),
        (
            HUB_SQL,
            "CREATE VIEW IF NOT EXISTS flight_recent AS SELECT 1;\n",
            "CREATE VIEW recent AS SELECT * FROM flight_db;\n",
        ),
        (
            HUB_SQL,
            "CREATE UNIQUE INDEX IF NOT EXISTS k ON `main`.`flight_sql`(n);\n",
            "CREATE INDEX k ON sql_log(n);\n",
        ),
        (
            HUB_SQL,
            "CREATE TABLE tasks2(id INTEGER); -- then\nALTER TABLE\n  flight_slow ADD COLUMN x;\n",
            "CREATE TABLE tasks2(id INTEGER); -- CREATE TABLE flight_slow(x) moved to hub.flight.db\n",
        ),
        (
            HUB_SQL,
            "CREATE INDEX k ON tasks(id);\nCREATE TRIGGER t AFTER UPDATE OF kind\n  ON flight_events BEGIN SELECT 1; END;\n",
            "CREATE INDEX k ON tasks(id);\nSELECT * FROM a JOIN b ON flight_events.id = b.id;\n",
        ),
        (
            HUB_PY,
            'SQL = """\nCREATE TABLE IF NOT EXISTS\n    flight_requests (span INTEGER)\n"""\n',
            'SQL = """\nDROP TABLE IF EXISTS\n    flight_requests\n"""  # CREATE TABLE flight_requests moved\n',
        ),
        (
            HUB_SQL,
            "CREATE /* legacy */ TABLE flight_events(id INTEGER);\n",
            "/* CREATE TABLE flight_events(id INTEGER);\n   moved to hub.flight.db */\nSELECT 1;\n",
        ),
        (HUB_SQL, "ALTER TABLE 'flight_events' ADD COLUMN x;\n", "ALTER TABLE 'events' ADD COLUMN flight_x;\n"),
        (HUB_SQL, 'CREATE INDEX "by kind-2" ON flight_events(kind);\n', 'CREATE INDEX "by kind-2" ON events(kind);\n'),
        (
            HUB_PY,
            'c.execute("-- setup\\nCREATE TABLE flight_events(id INTEGER)")\n',
            'c.execute("-- CREATE TABLE flight_events(id) moved")\n',
        ),
        (
            HUB_PY,
            'c.execute("SELECT 1 -- x", "CREATE TABLE flight_events(id INTEGER)")\n',
            'c.execute("SELECT 1 -- x", "CREATE TABLE events(id INTEGER)")\n',
        ),
        (
            HUB_PY,
            'SQL = "CREATE /* old */ TABLE \'main\'.\'flight_db\'(x)"\n',
            'SQL = "/* CREATE TABLE flight_db(x) */ SELECT 1"\n',
        ),
    ],
)
def test_no_flight_in_hub_bans_a_flight_table_made_or_changed_and_allows_its_drop(path, bad, good):
    assert hits(path, bad).get("no-flight-in-hub") == 1
    assert "no-flight-in-hub" not in hits(path, good)


def test_no_flight_in_hub_names_the_line_a_statement_starts_on():
    text = "-- one\nCREATE TABLE\n  flight_events(id INTEGER);\nCREATE INDEX k\n  ON flight_events(id);\n"
    found = landmines.hits_in(HUB_SQL, text, [landmines.BY_ID["no-flight-in-hub"]])["no-flight-in-hub"]
    assert found == [(2, "CREATE TABLE"), (4, "CREATE INDEX k")]


def test_no_flight_in_hub_keeps_line_numbers_past_a_block_comment_and_sees_past_globs():
    text = "/* one\n   two */\nCREATE TABLE flight_events(id INTEGER);\n"
    found = landmines.hits_in(HUB_SQL, text, [landmines.BY_ID["no-flight-in-hub"]])["no-flight-in-hub"]
    assert [number for number, _ in found] == [3]
    # A glob's /* in one Python string and */ in a later one are no comment hiding the DDL between them.
    py = 'A = "docs/*.md"\nB = "CREATE TABLE flight_events(id INTEGER)"\nC = "src/**/x"\n'
    assert hits(HUB_PY, py).get("no-flight-in-hub") == 1


def test_no_flight_in_hub_leaves_the_flight_file_the_shipped_migrations_and_tests_alone():
    sql = "CREATE TABLE flight_events(id INTEGER);\nALTER TABLE flight_slow ADD COLUMN parts TEXT;\n"
    py = 'A = "CREATE TABLE flight_events(id INTEGER)"\nB = "ALTER TABLE flight_slow ADD COLUMN parts TEXT"\n'
    rule = [landmines.BY_ID["no-flight-in-hub"]]
    for path in (
        "backend/flight.py",
        "backend/migrations/baseline.sql",
        "backend/tests/fixtures/schema_floor.sql",
        "backend/tests/test_flight_db.py",
        "clients/thing.py",
        "docs/observability.md",
    ):
        assert landmines.hits_in(path, py if path.endswith(".py") else sql, rule) == {}, path
    for path in (HUB_SQL, HUB_PY, "backend/hubdb.py", "backend/flight_file.py"):
        found = landmines.hits_in(path, py if path.endswith(".py") else sql, rule)
        assert len(found["no-flight-in-hub"]) == 2, path


@pytest.mark.parametrize(
    ("path", "bad", "good"),
    [
        ("desktop/package.json", '    "@tauri-apps/api": "^2.0.0",\n', '    "electron-updater": "^6.6.2",\n'),
        ("runner-rs/Cargo.toml", 'tauri = { version = "2", features = [] }\n', 'serde = "1"\n'),
        ("app/Cargo.toml", 'tauri-plugin-updater = "2"\n', 'tokio = "1"\n'),
        ("app/Cargo.toml", "[dependencies.tauri]\n", "[dependencies.serde]\n"),
        ("scripts/build.sh", "cargo tauri build --target universal-apple-darwin\n", "npm run pack:mac\n"),
        (
            ".github/workflows/app.yml",
            "      - uses: tauri-apps/tauri-action@v0\n",
            "      - run: npx electron-builder\n",
        ),
        (".github/workflows/app.yml", "name: Tauri app\n", "# The Tauri app (app/, app.yml) was built beside it.\n"),
        ("backend/downloads.py", 'CONF = "app/src-tauri/tauri.conf.json"\n', 'FEED = "latest-mac.yml"\n'),
        (
            "docs/desktop.md",
            'config = json.loads(Path("app/tauri.conf.json").read_text())\n',
            "Icons: `desktop/build/`.\n",
        ),
        ("docs/desktop.md", 'OVERRIDE="$BUILD_ROOT/tauri.override.json"\n', 'OUT="$BUILD_ROOT/app"\n'),
        ("README.md", "One Rust crate (`app/`, Tauri 2) builds the app.\n", "The Electron app (`desktop/`).\n"),
        ("CLAUDE.md", "- `app/` (Tauri) is the older desktop shell.\n", "- `desktop/` (Electron) is the shell.\n"),
        ("docs/releasing.md", "`TAURI_SIGNING_PRIVATE_KEY` signs the updater.\n", "`DESKTOP_MAC_CERT` signs it.\n"),
        (
            "backend/assets/tico/README.md",
            "- `app/icons/*`: the PNGs `tauri.conf.json` lists.\n",
            "- Alpha Centauri.\n",
        ),
        (
            "web/src/desktop/index.ts",
            "import { invoke } from '@tauri-apps/api/core';\n",
            "import { bridge } from './bridge';\n",
        ),
        ("clients/tico.py", 'HINT = "run cargo-tauri"\n', 'HINT = "run npm"\n'),
        ("runner-rs/Cargo.toml", '"tauri" = "2"\n', '"serde" = "1"\n'),
        (
            "runner-rs/Cargo.toml",
            'shell = { package = "tauri", version = "2" }\n',
            'json = { package = "serde_json" }\n',
        ),
        ("runner-rs/Cargo.toml", '[target.x.dependencies."tauri"]\n', '[target.x.dependencies."tokio"]\n'),
        ("app/bootstrap.sh", "cargo tauri build\n", "npm run build\n"),
        ("README-build.md", "Build the Tauri shell first.\n", "Build the Electron app first.\n"),
        ("scripts/build.sh", "cargo   tauri build\n", "cargo   build\n"),
        ("app/Cargo.toml", "[dependencies . tauri]\n", "[dependencies . serde]\n"),
        (
            "app/Cargo.toml",
            "[target.'cfg(target_os = \"macos\")'.dependencies.tauri]\n",
            "[target.'cfg(target_os = \"macos\")'.dependencies.objc2]\n",
        ),
        (
            "app/Cargo.toml",
            '[target."cfg(unix)".build-dependencies."tauri"]\n',
            '[target."cfg(unix)".dependencies.tokio]\n',
        ),
    ],
)
def test_no_tauri_bans_the_tauri_app_coming_back(path, bad, good):
    assert hits(path, bad).get("no-tauri") == 1
    assert "no-tauri" not in hits(path, good)


def test_no_tauri_bans_a_file_named_for_tauri_whatever_it_holds():
    for path in (
        "app/src-tauri/src/main.rs",
        ".github/workflows/tauri.yml",
        "app/Tauri.toml",
        "scripts/tauri_build.py",
    ):
        assert hits(path, "x = 1\n").get("no-tauri") == 1, path


def test_no_tauri_counts_a_binary_file_at_a_tauri_path(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    icon = tmp_path / "app/src-tauri/icons/icon.png"
    icon.parent.mkdir(parents=True)
    icon.write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe\x00")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe\x00")
    git(tmp_path, "add", "-A")
    monkeypatch.setattr(landmines, "ROOT", tmp_path)
    tracked = landmines.tracked_files
    monkeypatch.setattr(landmines, "tracked_files", lambda: tracked(tmp_path))
    found = landmines.scan([landmines.BY_ID["no-tauri"]])
    assert list(found) == ["app/src-tauri/icons/icon.png"]


def test_no_tauri_leaves_history_tests_of_its_removal_and_customer_repositories_alone():
    text = "Tauri 2 built app/ with cargo tauri build and app/tauri.conf.json.\n"
    for path in (
        "skills/honest-code/LESSONS.md",
        "CHANGELOG.md",
        "desktop/CHANGELOG.md",
        "docs/plans/2026-11-core-simplification.md",
        "runner-rs/src/worktrees.rs",
        "templates/catalog/builder/README.md",
    ):
        assert "no-tauri" not in hits(path, text), path
    # A name that only contains the letters is not named for Tauri.
    for path in ("docs/alpha-centauri.md", "backend/centauri.py"):
        assert "no-tauri" not in hits(path, "Alpha Centauri is the nearest star.\n"), path
    # A Python comment or a test that names the retired app is not the app coming back.
    removed = '# GLib left with app/ (the Tauri shell)\nTAURI = ["latest.json"]\ndef test_only_the_tauri_app(): pass\n'
    assert "no-tauri" not in hits("backend/tests/test_downloads.py", removed)
    assert "no-tauri" not in hits("scripts/tests/test_osv_gate.py", removed)


@pytest.mark.parametrize(
    ("path", "bad", "good"),
    [
        (APP, "import asyncio\nasyncio.create_task(loop())\n", "workers.add('loop', loop)\n"),
        (APP, "import asyncio as aio\naio.create_task(loop())\n", "aio.sleep(0)\n"),
        (APP, "from asyncio import create_task\ncreate_task(loop())\n", "create_task(request, body)\n"),
        (APP, "from asyncio import create_task as spawn\nspawn(loop())\n", "spawn = 1\n"),
        (
            APP,
            "asyncio.get_running_loop().create_task(loop())\n",
            "asyncio.get_running_loop().run_in_executor(None, f)\n",
        ),
        (APP, "asyncio.ensure_future(loop())\n", "await asyncio.wait_for(stop.wait(), timeout=60)\n"),
        (
            APP,
            "async def a():\n    async with asyncio.TaskGroup() as aio:\n        aio.create_task(x())\n\n\n"
            "def b():\n    import asyncio as aio\n\n    aio.create_task(loop())\n",
            "from asyncio import TaskGroup as TG\n\n\nasync def run():\n    async with TG() as g:\n        g.create_task(work())\n",
        ),
        (
            APP,
            "from asyncio import create_task as spawn\n\n\nasync def start(items):\n    [spawn for spawn in items]\n"
            "    spawn(work())\n",
            "async def start(items):\n    [create_task for create_task in items]\n    create_task(request)\n",
        ),
        (
            APP,
            "from asyncio.tasks import ensure_future as launch\nlaunch(work())\n",
            "from asyncio.tasks import gather\ngather(work())\n",
        ),
        (
            APP,
            "if on: from asyncio import create_task as ct; ct(work())\n",
            "def a():\n    from asyncio import create_task\n\n\ndef b(create_task):\n    create_task(request)\n",
        ),
        (
            APP,
            "def b():\n    from asyncio import create_task\n    create_task(work())\n",
            "async def run():\n    async with asyncio.TaskGroup() as group:\n        group.create_task(work())\n",
        ),
        (
            APP,
            "asyncio.create_task(\n    loop(),\n    name='x',\n)\n",
            "cap, create_task, preflight = register_task_routes(app)\ntasks.install(app, create_task)\n",
        ),
    ],
)
def test_no_lifespan_task_finds_a_raw_task_in_the_app_and_not_the_task_helper(path, bad, good):
    assert hits(path, bad).get("no-lifespan-task") == 1
    assert "no-lifespan-task" not in hits(path, good)


def test_no_lifespan_task_reads_only_the_app_and_only_code():
    assert hits(APP, '# asyncio.create_task(loop()) would die silently\nHELP = "asyncio.create_task(x)"\n') == {}
    for path in ("backend/lifespan_workers.py", "backend/tasks.py", "backend/tests/test_app.py", "clients/x.py"):
        assert "no-lifespan-task" not in hits(path, "import asyncio\nasyncio.create_task(loop())\n"), path


ROUTE = "    @app.get('/x')\n    def x():\n        pass\n"
DEEP = ROUTE.replace("    ", "        ")


@pytest.mark.parametrize(
    ("bad", "good"),
    [
        ("def install(app, store, auth):\n" + ROUTE, "def install_id(c):\n" + ROUTE),
        ("def register_people(app, store):\n" + ROUTE, "def register_people(admin_only, app, store):\n" + ROUTE),
        (
            "def install(app: FastAPI, store: Any) -> None:\n" + ROUTE,
            "def install(c: Any, app: FastAPI) -> None:\n" + ROUTE,
        ),
        ("def register_foo(app: 'FastAPI', store):\n" + ROUTE, "def register(c, who, digest):\n" + ROUTE),
        ("def install(\n    app,\n    store,\n):\n" + ROUTE, "def install(\n    store,\n    app,\n):\n" + ROUTE),
        (
            "def register(  # the old way\n    app: Any, store: Any\n) -> None:\n" + ROUTE,
            "def installer(app):\n    pass\n",
        ),
        ("async def install_calls(app, store):\n" + ROUTE, "def install_routes(application, store):\n" + ROUTE),
        ("def _install_features(app, settings):\n" + ROUTE, "def _installer(c):\n" + ROUTE),
        (
            "def _register_updates(app):\n    app.add_api_route('/u', u)\n",
            "def _register_updates(app):\n    other(app)\n",
        ),
        ("def install(*, app, store):\n" + ROUTE, "def install(store, *, app):\n" + ROUTE),
        (
            "def register(app, /, store):\n    app.router.add_api_route('/x', x)\n",
            "def register(app: str):\n    return app\n",
        ),
        (
            "class Mount:\n    def install(self, app, store):\n" + DEEP,
            "class Mount:\n    def install(self, store, app):\n" + DEEP,
        ),
        (
            "class Mount:\n    @classmethod\n    def register(klass: type, app):\n        app.mount('/s', s)\n",
            "class Mount:\n    @staticmethod\n    def register(store, app):\n        app.mount('/s', s)\n",
        ),
        (
            "class Mount:\n    @staticmethod\n    def install(app):\n        app.websocket('/w')(w)\n",
            "def install(self, app):\n" + ROUTE,
        ),
        (
            "def register(app):\n    @app.post('/register')\n    def handle(body):\n        pass\n",
            "app = api_routing.router()\n\n\n@app.post('/register')\ndef register(app: Payload):\n    return app\n",
        ),
        (
            "def install(app, store):\n    api_routing.include(app, router(store))\n",
            "def install(app, store):\n    api_routing.include(other, router(store))\n",
        ),
        (
            "from .api_routing import include\n\n\ndef _register_x(app):\n    include(app, r)\n",
            "def _register_x(app):\n    seal(app, r)\n",
        ),
        (
            "def install(app):\n    app.add_api_websocket_route('/w', w)\n",
            "def install(app, settings):\n    app.add_middleware(CORSMiddleware, allow_origins=settings.origins)\n",
        ),
        ("def f():\n    def register_routes(app=None):\n" + DEEP, "def router():\n    return api_routing.router()\n"),
    ],
)
def test_no_install_closure_finds_each_app_installer_that_adds_routes(bad, good):
    assert hits(ROUTES, bad).get("no-install-closure") == 1
    assert "no-install-closure" not in hits(ROUTES, good)


def test_no_install_closure_reports_the_def_line_and_reads_only_shipped_backend_code():
    text = "x = 1\n\n\ndef install(\n    app,\n    store,\n):\n" + ROUTE
    assert landmines.hits_in(ROUTES, text, landmines.RULES)["no-install-closure"] == [(4, "def install(")]
    assert hits(ROUTES, '"""def install(app, store): app.get(1)."""\n# def register(app):\n') == {}
    for path in ("backend/tests/test_thing.py", "backend/tests/helpers/app.py", "clients/x.py", "scripts/x.py"):
        assert "no-install-closure" not in hits(path, "def install(app, store):\n" + ROUTE), path


@pytest.mark.parametrize(
    ("bad", "good"),
    [
        ("from fastapi import APIRouter\nr = APIRouter()\n", "from . import api_routing\nr = api_routing.router()\n"),
        ("import fastapi\nr = fastapi.APIRouter(prefix='/x')\n", "def router() -> fastapi.APIRouter:\n    pass\n"),
        ("from fastapi import APIRouter as R\nr = R()\n", "from fastapi import APIRouter as R\nr: R\n"),
        ("from fastapi.routing import APIRouter as Rt\nr = Rt(tags=['x'])\n", "from fastapi.routing import APIRoute\n"),
        (
            "if on: from fastapi import APIRouter as R; r = R()\n",
            "def f():\n    from fastapi import APIRouter as R\n\n\nR()\n",
        ),
        (
            "from fastapi import APIRouter\n\n\nclass Mine(APIRouter):\n    pass\n",
            "class Mine(api_routing.TicoRoute):\n    pass\n",
        ),
        (
            "import fastapi.routing\n\n\nclass Mine(fastapi.routing.APIRouter):\n    pass\n",
            "class Mine(Router):\n    pass\n",
        ),
        ("app.include_router(r)\n", "api_routing.include(app, r)\n"),
        ("app.include_router(\n    r,\n    prefix='/x',\n)\n", "include_router = None\n"),
    ],
)
def test_no_bare_apirouter_finds_a_bare_router_and_include_router(bad, good):
    assert hits(ROUTES, bad).get("no-bare-apirouter") == 1
    assert "no-bare-apirouter" not in hits(ROUTES, good)


def test_no_bare_apirouter_allows_api_routing_tests_and_text():
    bare = "from fastapi import APIRouter\nr = APIRouter()\napp.include_router(r)\n"
    for path in ("backend/api_routing.py", "backend/tests/test_api_routing.py", "clients/x.py"):
        assert "no-bare-apirouter" not in hits(path, bare), path
    assert hits(ROUTES, '# never app.include_router(r)\nHELP = "APIRouter()"\n') == {}


def test_core_imports_app_counts_each_non_core_module_of_a_multi_line_import():
    text = "from . import (\n    mail,\n    tasks,  # Core\n    calendar_api,\n    growth_core as growth,\n)\n"
    found = landmines.hits_in(CORE, text, landmines.RULES)["core-imports-app"]
    assert found == [(1, "from . import ("), (1, "from . import ("), (1, "from . import (")]


def test_core_imports_app_names_every_non_core_family():
    families = (
        "finance bookkeeper bills_address growth growth_sync market marketing_tasks market_sources lenses "
        "calendar_api call_notes calls live_meetings meetings meeting_items mail mail_lib mailboxes mailbox_access "
        "email_sending letters postal_mail slack_app granola_mcp gcal_live gcal_watch finance_routes finance_ads_routes call_ring "
        "callbacks"
    ).split()
    assert hits(CORE, "".join(f"from . import {name}\n" for name in families)) == {"core-imports-app": len(families)}
    core = "tasks people entities turn_budgets calendar emails settings_admin".split()
    assert hits(CORE, "".join(f"from . import {name}\n" for name in core)) == {}


def test_core_imports_app_reads_only_core_backend_code():
    text = "from .mail import send\nfrom . import calls\n"
    for path in (
        "backend/mail_compose.py",
        "backend/finance/actions.py",
        "backend/tests/test_tasks.py",
        "clients/x.py",
    ):
        assert "core-imports-app" not in hits(path, text), path


# The Core files whose Finance calls moved onto registries Finance fills (A-3b): webhook presets and deliveries
# (backend/webhook_hooks.py), rule actions (backend/rules.py register_event_action) and custody
# (backend/custody_hooks.py). None imports any of Finance, finance.actions included.
OFF_FINANCE = (
    "backend/trigger_presets.py",
    "backend/triggers.py",
    "backend/hook_relay.py",
    "backend/rules.py",
    "backend/api_tools.py",
    "backend/vault_rotate.py",
    "backend/devcopy.py",
    "backend/store.py",
)


@pytest.mark.parametrize("path", OFF_FINANCE)
def test_core_files_on_finance_registries_import_nothing_of_finance(path):
    text = (ROOT / path).read_text()
    found = [
        (number, target)
        for _index, number, target in landmines.import_statements(text)
        if landmines.resolve(path, target).split(".")[:2] == ["backend", "finance"]
    ]
    assert found == [], f"{path} imports Finance: {found}"


def test_core_imports_module_counts_each_module_package_core_imports():
    text = (
        "from .modules.support import support, support_hq\n"
        "from backend.modules.demo.demo_sections.finance import CONTENT\n"
        "from .modules.feedback import feedback\n"
        "import backend.modules.demo.demo_clock\n"
        "from . import modules\n"
    )
    assert hits(CORE, text) == {"core-imports-module": 5}
    assert hits("backend/entities/places/x.py", "from ...modules.support import support_access\n") == {
        "core-imports-module": 1
    }


def test_core_imports_module_lets_registration_and_the_modules_themselves_import():
    text = "from .modules.support import support\nfrom backend.modules.demo import demo\n"
    for path in (
        "backend/app.py",
        "backend/api_routing.py",
        "backend/demo/__main__.py",
        "backend/modules/feedback/feedback.py",
        "backend/modules/demo/demo_sections/finance.py",
        "backend/tests/test_support.py",
        "backend/tests/helpers/support.py",
        "clients/x.py",
        "scripts/x.py",
    ):
        assert "core-imports-module" not in hits(path, text), path


def test_no_module_but_finance_imports_finance_eagerly_or_inside_a_function():
    """Finance can be off for a company (task 5713): Mail and the Demo reach it through backend/area_hooks.py,
    and each import of its package from another module counts, one hit per statement."""
    text = (
        "from backend.modules.finance.finance.context import load\n"
        "from backend.modules.finance.finance.store import ads as SA\n"
        "import backend.modules.finance.registration\n"
        "def wire():\n"
        "    from backend.modules.finance.finance import ad_import\n"
    )
    for path in (
        "backend/modules/support/support_finance.py",
        "backend/modules/channels/mail/email_sending.py",
        "backend/modules/demo/demo_sections/finance.py",
    ):
        assert hits(path, text) == {"module-imports-finance": 4}, path
    for path in ("backend/modules/finance/registration.py", "backend/tests/test_finance_off_mode.py", "backend/app.py"):
        assert "module-imports-finance" not in hits(path, text), path
    relative = "from ..finance.finance.context import load\ndef wire():\n    from ..finance.finance import ad_import\n"
    assert hits("backend/modules/support/support_finance.py", relative) == {"module-imports-finance": 2}
    assert hits("backend/modules/channels/mail/email_sending.py", "from ...finance import delivery\n") == {
        "module-imports-finance": 1
    }
    calls = "from backend import area_hooks\nfrom ..demo_sections import mail\n"
    assert hits("backend/modules/demo/demo_sections/finance.py", calls) == {}


@pytest.mark.parametrize("path", ["backend/scheduler.py", "backend/pins.py", "backend/task_asks.py"])
def test_a_new_module_import_in_a_core_file_that_is_not_a_registrar_fails_the_check(path):
    """Against the baselines in this tree, one more Core import of a package under backend/modules/ in a Core file is a
    problem, the scheduler included (task 4702)."""
    root = Path(__file__).resolve().parents[2]
    text = (root / path).read_text(encoding="utf-8") + "\n\ndef later():\n    from .modules.support import support\n"
    found = landmines.hits_in(path, text, landmines.RULES)
    baseline = {k: v for k, v in landmines.read_baseline().items() if k == path}
    problems = landmines.compare({path: found}, baseline)
    assert [p for p in problems if p.startswith(f"core-imports-module: {path} has ")], problems


def module_packages():
    """Each package under backend/modules/, and each channel under backend/modules/channels/, as a dotted name."""
    modules = ROOT / "backend" / landmines.MODULES
    found = sorted(modules.glob("*/__init__.py")) + sorted(modules.glob("channels/*/__init__.py"))
    return [init.parent.relative_to(ROOT).as_posix().replace("/", ".") for init in found]


def test_core_imports_module_is_a_ban_on_every_package_under_backend_modules():
    """Every module reaches Core only through its registration (C-4c and C-4b, tasks 4543, 4702, 4703, 4719, 4720 and
    4721), so a new Core import of any package under backend/modules/ fails whatever a baseline says. The registrars
    may import what they register."""
    assert landmines.BY_ID["core-imports-module"].mode == "ban"
    packages = module_packages()
    assert {
        "backend.modules.support",
        "backend.modules.demo",
        "backend.modules.channels.mail",
    } <= set(packages)
    for package in packages:
        text = f"from {package} import x\n"
        found = {CORE: landmines.hits_in(CORE, text, landmines.RULES)}
        assert {rule: len(lines) for rule, lines in found[CORE].items()} == {"core-imports-module": 1}, package
        problems = landmines.compare(found, {CORE: {"core-imports-module": 1}})
        assert any("core-imports-module is a ban and has no baseline" in p for p in problems), package
        assert any("has 1, its baseline allows 0" in p for p in problems), package
        for path in ("backend/app.py", "backend/api_routing.py", "backend/demo/__main__.py"):
            assert hits(path, text) == {}, (path, package)


def test_a_counted_non_core_import_swapped_for_a_module_import_fails():
    """A Core file with a core-imports-app allowance (a Finance import) that swaps it for a Support import keeps its
    import count but fails: the module import is a ban hit, and the freed allowance is stale (Reviewer 2 on #5577)."""
    path = "backend/execution.py"
    found = {path: landmines.hits_in(path, "from .modules.support import support\n", landmines.RULES)}
    problems = landmines.compare(found, {path: {"core-imports-app": 1}})
    assert any(p.startswith(f"core-imports-module: {path} has 1, its baseline allows 0") for p in problems), problems
    assert any(p.startswith(f"core-imports-app: {path} now has 0") for p in problems), problems


def test_no_core_file_imports_a_module_outside_the_registrars():
    """The tree holds the ban: no Core file outside the registrars imports a package under backend/modules/."""
    tracked = subprocess.run(
        ["git", "ls-files", "backend"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout.split()
    found = [
        f"{path}:{line}"
        for path in tracked
        if landmines.core_without_registrars(path)
        for line in landmines.core_imports_module(path, (ROOT / path).read_text(encoding="utf-8"))
    ]
    assert found == []


def test_a_module_under_backend_modules_is_not_core():
    text = "from backend import mail\nfrom backend.finance import reads\nfrom backend import growth\n"
    for path in ("backend/modules/demo/demo.py", "backend/modules/demo/demo_sections/finance.py"):
        assert hits(path, text) == {}, path
        assert hits(path, "from ...growth import x\nfrom .. import demo_content\n") == {}, path
    assert hits(CORE, text) == {"core-imports-app": 3}


def test_finance_under_backend_modules_is_a_module_and_its_old_names_stay_non_core():
    """A-4 moved Finance into backend/modules/finance/. A Core import of it is core-imports-module, a ban, except in the
    registrars; a new finance*.py, bookkeeper or bills_address at the top of backend/ is still Non-Core, so a Core
    import of one counts, and the file itself is not Core."""
    moved = (
        "from .modules.finance import registration\n"
        "from backend.modules.finance.finance import actions\n"
        "from .modules.finance import bookkeeper\n"
    )
    assert hits(CORE, moved) == {"core-imports-module": 3}
    for path in ("backend/app.py", "backend/api_routing.py", "backend/demo/__main__.py"):
        assert hits(path, moved) == {}, path
    assert hits(CORE, "from . import finance_extra, bookkeeper, bills_address\nfrom .finance import x\n") == {
        "core-imports-app": 4
    }
    for path in ("backend/finance_extra.py", "backend/bookkeeper.py", "backend/finance/x.py"):
        assert not landmines.core_backend(path), path


def test_market_is_gone_and_its_old_names_stay_non_core():
    """Market is removed: no package under backend/modules/market/ and no market*.py at the top of backend/. A new
    market*.py there would still be Non-Core, so a Core import of one counts, and the file is not Core."""
    root = Path(__file__).resolve().parents[2]
    assert not (root / "backend/modules/market").exists()
    assert sorted(p.name for p in (root / "backend").glob("market*")) == []
    assert hits(CORE, "from . import market_extra, market_watch\n") == {"core-imports-app": 2}
    assert not landmines.core_backend("backend/market_extra.py")


def test_a_core_module_named_like_a_module_package_is_not_one():
    text = "from . import modules_list, support, demo, feedback\nfrom .support_notes import x\n"
    assert hits(CORE, text) == {}


def test_a_production_module_named_like_a_test_is_read_and_a_test_folder_is_not():
    text = "from .mail import send\nimport runner_support.op\n"
    assert hits("backend/test_receipts.py", text) == {"core-imports-app": 1, "no-runner-support-import": 1}
    assert hits("backend/preconftest.py", text) == {"core-imports-app": 1, "no-runner-support-import": 1}
    assert hits("clients/preconftest.py", text) == {"no-runner-support-import": 1}
    for path in ("backend/tests/helpers/fake.py", "backend/conftest.py", "clients/tests/test_x.py"):
        assert hits(path, text) == {}, path


def test_each_statement_on_one_line_is_its_own_hit():
    text = "import runner_support.engine; import runner_support.op\nfrom . import mail; from . import mailboxes\n"
    assert hits(CORE, text) == {"no-runner-support-import": 2, "core-imports-app": 2}


def test_an_import_inside_a_string_is_not_an_import():
    text = 'HELP = """\nfrom .mail import send\nimport runner_support\n"""\n'
    assert hits(CORE, text) == {}


@pytest.fixture(autouse=True)
def _git_finds_the_repository_by_its_folder(monkeypatch):
    """A hook exports GIT_DIR and GIT_INDEX_FILE; unset, every git call here (landmines' own included) reads the scratch
    repository its cwd names."""
    for name in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"):
        monkeypatch.delenv(name, raising=False)


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def test_a_new_file_under_runner_support_is_banned_and_an_old_or_test_file_is_not(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "t@example.com")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "runner_support").mkdir()
    (tmp_path / "runner_support/engine.py").write_text("x = 1\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    git(tmp_path, "branch", "base")
    (tmp_path / "runner_support/tests").mkdir()
    for name in ("runner_support/new_job.py", "runner_support/shell_init/zsh-x", "runner_support/tests/test_job.py"):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("x = 2\n")
    (tmp_path / "runner_support/engine.py").write_text("x = 3\n")
    git(tmp_path, "add", "-A")

    found = landmines.new_files(tmp_path, "base")
    assert sorted(found) == ["runner_support/new_job.py", "runner_support/shell_init/zsh-x"]
    problems = landmines.compare(found, {})
    assert len(problems) == 2
    assert all("no-new-runner-support-module" in p and "runner-rs" in p for p in problems)


def test_a_file_main_deleted_after_the_branch_point_is_not_new(tmp_path):
    git(tmp_path, "init", "-q", "-b", "base")
    git(tmp_path, "config", "user.email", "t@example.com")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "runner_support").mkdir()
    for name in ("engine.py", "old_job.py"):
        (tmp_path / "runner_support" / name).write_text("x = 1\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "branch point")
    git(tmp_path, "checkout", "-qb", "work")
    git(tmp_path, "checkout", "-q", "base")
    git(tmp_path, "rm", "-q", "runner_support/old_job.py")
    git(tmp_path, "commit", "-qm", "main deletes a module")
    git(tmp_path, "checkout", "-q", "work")
    (tmp_path / "runner_support/new_job.py").write_text("x = 2\n")
    git(tmp_path, "add", "-A")

    assert sorted(landmines.new_files(tmp_path, "base")) == ["runner_support/new_job.py"]


def test_a_pattern_inside_a_string_or_a_comment_is_not_a_hit():
    text = 'WORKER = "import time\\ntime.sleep(60)\\n"\n# time.sleep(1) would race here\nx = f"{time}"\n'
    assert hits(PY, text) == {}


def test_a_rule_only_reads_the_files_in_its_scope():
    assert hits("backend/store.py", "time.sleep(1)\n") == {}
    assert hits("ui/app/chat.ts", "await page.waitForTimeout(5);\n") == {}


def test_a_count_above_its_baseline_fails_and_prints_every_hit():
    found = {PY: {"no-fixed-sleep-py": [(3, "time.sleep(1)"), (9, "time.sleep(2)")]}}
    problems = landmines.compare(found, {PY: {"no-fixed-sleep-py": 1}})
    assert len(problems) == 1
    assert "has 2, its baseline allows 1" in problems[0]
    assert f"{PY}:3: time.sleep(1)" in problems[0] and f"{PY}:9: time.sleep(2)" in problems[0]
    assert "Stream.until" in problems[0]


def test_a_count_below_its_baseline_fails_as_stale():
    problems = landmines.compare({}, {PY: {"no-fixed-sleep-py": 2}})
    assert problems == [
        f"no-fixed-sleep-py: {PY} now has 0; lower its baseline to 0 with "
        "`python3 scripts/landmines.py --write` in this commit"
    ]


def test_an_equal_count_passes():
    found = {PY: {"no-unittest-mock": [(1, "from unittest import mock")]}}
    assert landmines.compare(found, {PY: {"no-unittest-mock": 1}}) == []


def test_a_ban_fails_on_one_hit_whatever_the_baseline_says():
    found = {"pytest.ini": {"no-retry": [(2, "addopts = --reruns 2")]}}
    problems = landmines.compare(found, {"pytest.ini": {"no-retry": 1}})
    assert any("is a ban and has no baseline" in p for p in problems)
    assert any("has 1, its baseline allows 0" in p for p in problems)


def test_write_never_records_a_ban():
    found = {"pytest.ini": {"no-retry": [(2, "x")]}, PY: {"no-fixed-sleep-py": [(1, "y")]}}
    assert landmines.counts_of(found) == {"pytest.ini": {}, PY: {"no-fixed-sleep-py": 1}}


def test_the_shared_wait_helper_is_the_one_file_whose_poll_may_sleep():
    poll = "import time\ntime.sleep(0.01)\n"
    assert "no-fixed-sleep-py" not in hits(landmines.WAIT_HELPER, poll)
    assert hits("backend/tests/helpers/other.py", poll).get("no-fixed-sleep-py") == 1


def test_a_baseline_that_grew_against_the_base_fails():
    problems = landmines.growth({PY: {"no-fixed-sleep-py": 3}}, {PY: {"no-fixed-sleep-py": 2}}, {"no-fixed-sleep-py"})
    assert len(problems) == 1 and "grew from 2 to 3" in problems[0]


def test_a_rule_the_base_does_not_have_brings_its_own_baseline():
    assert landmines.growth({PY: {"no-fixed-sleep-py": 3}}, {}, {"no-retry"}) == []
    assert landmines.growth({PY: {"no-fixed-sleep-py": 3}}, {}, None) == []


def test_a_renamed_file_carries_its_base_baseline():
    old, new = "backend/support.py", "backend/modules/support/support.py"
    base = {old: {"no-install-closure": 1}}
    rules = {"no-install-closure"}
    assert landmines.growth({new: {"no-install-closure": 1}}, base, rules, {old: new}) == []
    problems = landmines.growth({new: {"no-install-closure": 2}}, base, rules, {old: new})
    assert len(problems) == 1 and "grew from 1 to 2" in problems[0]
    assert len(landmines.growth({new: {"no-install-closure": 1}}, base, rules)) == 1


def test_renames_since_reads_git_renames_against_the_base(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "t@example.com")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "backend").mkdir()
    body = "".join(f"def f{i}():\n    return {i}\n" for i in range(40))
    (tmp_path / "backend/support.py").write_text(body)
    (tmp_path / "backend/kept.py").write_text("x = 1\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    git(tmp_path, "branch", "base")
    (tmp_path / "backend/modules/support").mkdir(parents=True)
    git(tmp_path, "mv", "backend/support.py", "backend/modules/support/support.py")
    (tmp_path / "backend/modules/support/support.py").write_text("from backend import hubdb\n" + body)
    (tmp_path / "backend/new.py").write_text("y = 2\n")
    git(tmp_path, "add", "-A")
    assert landmines.renames_since(tmp_path, "base") == {"backend/support.py": "backend/modules/support/support.py"}


def test_a_core_import_of_a_module_moved_into_backend_modules_takes_its_core_imports_app_slot_with_it():
    """C-4c: Core's imports of Mail and the other channels counted as core-imports-app until the channels moved into
    backend/modules/channels/. The core-imports-app slots they held go with them, and nothing carries over to
    core-imports-module, a ban."""
    base = {CORE: {"core-imports-app": 2}}
    rules = {"core-imports-app", "core-imports-module"}
    shift = {CORE: {"core-imports-app": -2}}
    assert landmines.growth({}, base, rules, moved_in=shift) == []
    # A new Finance import in the slot the moved channel import left behind is new.
    problems = landmines.growth({CORE: {"core-imports-app": 1}}, base, rules, moved_in=shift)
    assert len(problems) == 1 and "core-imports-app" in problems[0] and "grew from 0 to 1" in problems[0]
    deeper = {CORE: {"core-imports-app": -3}}  # more taken away than the base counted
    problems = landmines.growth({CORE: {"core-imports-app": 1}}, base, rules, moved_in=deeper)
    assert len(problems) == 1 and "grew from 0 to 1" in problems[0]


def test_moved_imports_counts_the_base_imports_of_modules_that_moved_into_backend_modules(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "t@example.com")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "backend/mail_lib").mkdir(parents=True)
    body = "".join(f"def f{i}():\n    return {i}\n" for i in range(40))
    for name in ("mail.py", "mailboxes.py", "mail_lib/compose.py", "growth.py"):
        (tmp_path / "backend" / name).write_text(body)
    (tmp_path / "backend/tasks.py").write_text(
        "from . import hubdb, mail, mailboxes\nfrom .mail_lib.compose import f1\nfrom . import growth\n"
    )
    (tmp_path / "backend/people.py").write_text("from . import hubdb\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    git(tmp_path, "branch", "base")
    (tmp_path / "backend/modules/channels/mail/mail_lib").mkdir(parents=True)
    for name in ("mail.py", "mailboxes.py", "mail_lib/compose.py"):
        git(tmp_path, "mv", f"backend/{name}", f"backend/modules/channels/mail/{name}")
    (tmp_path / "backend/tasks.py").write_text(
        "from . import hubdb\nfrom .modules.channels.mail import mail, mailboxes\n"
        "from .modules.channels.mail.mail_lib.compose import f1\nfrom . import growth\n"
    )
    (tmp_path / "backend/people.py").write_text("from . import hubdb\nfrom .modules.channels.mail import mail\n")
    git(tmp_path, "add", "-A")
    renames = landmines.renames_since(tmp_path, "base")
    paths = ["backend/tasks.py", "backend/people.py"]
    # tasks.py imported three moved modules (growth did not move): its three core-imports-app hits on them (mail,
    # mailboxes, mail_lib) leave that rule's allowance with it. people.py imported none, so it has nothing to shift.
    shift = {"backend/tasks.py": {"core-imports-app": -3}}
    assert landmines.moved_imports(tmp_path, "base", renames, paths) == shift
    # Its imports at the new paths are core-imports-module hits, a ban: the move fails until they are gone.
    for path in paths:
        found = {path: landmines.hits_in(path, (tmp_path / path).read_text(), landmines.RULES)}
        assert any(p.startswith(f"core-imports-module: {path} has") for p in landmines.compare(found, {})), path


def test_a_registrar_loses_exactly_its_moved_imports_from_core_imports_app(tmp_path):
    """core-imports-app does not count backend/app.py's import of Growth under backend/modules/. The allowance a move
    takes away is counted the same way: one Growth import and one moved Mail import take away one slot, not zero, so
    no spare slot is left for a new Non-Core import."""
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "t@example.com")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "backend/modules/growth").mkdir(parents=True)
    (tmp_path / "backend/modules/growth/growth_sync.py").write_text("x = 1\n")
    (tmp_path / "backend/mail.py").write_text("".join(f"def f{i}():\n    return {i}\n" for i in range(40)))
    (tmp_path / "backend/app.py").write_text("from .modules.growth import growth_sync\nfrom . import mail\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    git(tmp_path, "branch", "base")
    (tmp_path / "backend/modules/channels/mail").mkdir(parents=True)
    git(tmp_path, "mv", "backend/mail.py", "backend/modules/channels/mail/mail.py")
    (tmp_path / "backend/app.py").write_text(
        "from .modules.growth import growth_sync\nfrom .modules.channels.mail import mail\n"
    )
    git(tmp_path, "add", "-A")
    renames = landmines.renames_since(tmp_path, "base")
    shift = landmines.moved_imports(tmp_path, "base", renames, ["backend/app.py"])
    assert shift["backend/app.py"]["core-imports-app"] == -1


def test_rules_at_reads_the_rule_ids_from_a_copy_of_this_script():
    source = Path(landmines.__file__).read_text(encoding="utf-8")
    ids = set(__import__("re").findall(r'^\s*Rule\(\s*\n\s*"([a-z0-9-]+)"', source, __import__("re").M))
    assert ids == set(landmines.BY_ID)


ROW = "| {id} | Do the thing. | {incidents} | {cls} | {seen} | {status} | {where} |\n"


def lessons(**row):
    fields = {
        "id": "L01",
        "incidents": "2026-11-03 #2294",
        "cls": "script",
        "seen": "1",
        "status": "open",
        "where": "-",
    }
    fields.update(row)
    return "| id | lesson | incidents | class | seen | status | where |\n|---|---|---|---|---|---|---|\n" + ROW.format(
        **fields
    )


def lesson_problems(text, exists=lambda path: True):
    return landmines.lesson_problems(text, set(landmines.BY_ID), exists)


def test_a_true_lessons_table_passes():
    text = lessons(
        incidents="2026-11-03 #2294; 2026-11-12 e9dece9583 (an empty commit; a rerun)",
        seen="2",
        status="encoded no-retry",
    )
    cited_elsewhere = (
        "L02",
        "L03",
        "L04",
        "L12",
        "L26",
        "L27",
        "L30",
        "L31",
        "L32",
        "L34",
        "L35",
        "L36",
        "L37",
        "L38",
        "L39",
        "L40",
        "L41",
        "L42",
        "L43",
        "L47",
        "L48",
        "L49",
        "L53",
        "L68",
        "L71",
    )  # the real rules cite rows this one-row table does not have
    assert [p for p in lesson_problems(text) if not any(i in p for i in cited_elsewhere)] == []


def test_seen_must_match_the_incidents():
    assert any("seen is 3 but it lists 1" in p for p in lesson_problems(lessons(seen="3")))


def test_an_incident_needs_a_pr_or_a_sha():
    assert any("needs a date and a PR number" in p for p in lesson_problems(lessons(incidents="2026-11-03 a rerun")))


def test_a_script_lesson_seen_twice_cannot_stay_open():
    text = lessons(incidents="2026-11-03 #1; 2026-11-04 #2", seen="2")
    assert any("still open" in p for p in lesson_problems(text))


def test_an_encoded_row_must_name_a_real_rule_or_script():
    assert any("is not in scripts/landmines.py" in p for p in lesson_problems(lessons(status="encoded no-such-rule")))
    missing = lessons(status="encoded `scripts/gone.py`")
    assert any("does not exist" in p for p in lesson_problems(missing, exists=lambda path: False))


def test_a_repeated_lesson_id_fails_and_is_named():
    text = lessons() + ROW.format(
        id="L01", incidents="2026-11-04 #2295", cls="judgment", seen="1", status="open", where="-"
    )
    assert any("L01 appears 2 times" in p for p in lesson_problems(text))


def test_a_rule_must_cite_a_lesson_that_exists():
    assert any("cites L02, which is not in" in p for p in lesson_problems(lessons()))


def test_the_real_lessons_file_passes():
    assert landmines.check_lessons() == []


HUBDB = "backend/hubdb.py"


@pytest.mark.parametrize(
    ("bad", "good"),
    [
        ("def note(conn, note_id):\n    pass\n", "note = hubdb_quiet_notes.note\n"),
        ("async def fetch(conn):\n    pass\n", "from .hubdb_history import history_event  # noqa: F401\n"),
        (
            "@private_task_write\ndef task_run_now(conn):\n    pass\n",
            "class Refused(Exception):\n    def rule(self): pass\n",
        ),
        ("if HAS_JOBS:\n    def jobs(conn):\n        pass\n", "if HAS_JOBS:\n    jobs = _jobs\n"),
        ("try:\n    import fast\nexcept ImportError:\n    def fast(): pass\n", "HELP = 'def help(): pass'\n"),
    ],
)
def test_no_new_hubdb_def_counts_each_top_level_function_in_hubdb(bad, good):
    assert hits(HUBDB, bad).get("no-new-hubdb-def") == 1
    assert "no-new-hubdb-def" not in hits(HUBDB, good)


def test_no_new_hubdb_def_skips_nested_functions_and_methods_and_reports_the_def_line():
    text = (
        "@decorated\n"
        "def outer(conn):\n"
        "    def inner():\n"
        "        pass\n"
        "    return inner\n"
        "\n\n"
        "class Box:\n"
        "    def method(self):\n"
        "        pass\n"
        "\n\n"
        "async def late():\n"
        "    pass\n"
    )
    assert landmines.hits_in(HUBDB, text, landmines.RULES)["no-new-hubdb-def"] == [
        (2, "def outer(conn):"),
        (13, "async def late():"),
    ]


def test_no_new_hubdb_def_reads_only_hubdb():
    text = "def helper(conn):\n    pass\n"
    assert hits(HUBDB, text) == {"no-new-hubdb-def": 1}
    for path in (
        "backend/hubdb_quiet_notes.py",
        "backend/hubdb_core.py",
        "backend/store.py",
        "backend/tests/test_hubdb.py",
    ):
        assert "no-new-hubdb-def" not in hits(path, text), path


def test_a_new_hubdb_def_above_its_baseline_fails_and_names_the_domain_modules():
    text = "def a(conn):\n    pass\n\n\ndef b(conn):\n    pass\n"
    found = {HUBDB: landmines.hits_in(HUBDB, text, [landmines.BY_ID["no-new-hubdb-def"]])}
    problems = landmines.compare(found, {HUBDB: {"no-new-hubdb-def": 1}})
    assert len(problems) == 1
    assert "has 2, its baseline allows 1" in problems[0] and f"{HUBDB}:5: def b(conn):" in problems[0]
    assert "domain module" in problems[0] and "L43" in problems[0]


def test_the_real_hubdb_count_equals_its_baseline():
    text = (landmines.ROOT / HUBDB).read_text(encoding="utf-8")
    count = len(landmines.hits_in(HUBDB, text, [landmines.BY_ID["no-new-hubdb-def"]])["no-new-hubdb-def"])
    assert count == landmines.read_baseline()[HUBDB]["no-new-hubdb-def"]


def hubdb_repo(tmp_path, text):
    git(tmp_path, "init", "-q", "-b", "base")
    git(tmp_path, "config", "user.email", "t@example.com")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "backend").mkdir()
    (tmp_path / HUBDB).write_text(text)
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "branch point")
    git(tmp_path, "checkout", "-qb", "work")


def test_deleting_one_hubdb_def_does_not_pay_for_a_new_one(tmp_path):
    hubdb_repo(tmp_path, "def old(conn):\n    pass\n\n\ndef kept(conn):\n    pass\n")
    (tmp_path / HUBDB).write_text("def kept(conn):\n    pass\n\n\nasync def brand_new(conn):\n    pass\n")
    text = (tmp_path / HUBDB).read_text()
    found = {HUBDB: landmines.hits_in(HUBDB, text, [landmines.BY_ID["no-new-hubdb-def"]])}
    assert landmines.compare(found, {HUBDB: {"no-new-hubdb-def": 2}}) == []  # the count alone lets the swap through
    problems = landmines.new_hubdb_defs(tmp_path, "base")
    assert len(problems) == 1
    assert f"{HUBDB}:5: async def brand_new(conn):" in problems[0] and "not in base" in problems[0]
    assert "L43" in problems[0]


def test_a_moved_or_kept_hubdb_def_is_not_new_and_a_def_main_added_after_the_branch_point_is_not_either(tmp_path):
    hubdb_repo(tmp_path, "def a(conn):\n    pass\n\n\ndef b(conn):\n    pass\n")
    git(tmp_path, "checkout", "-q", "base")
    (tmp_path / HUBDB).write_text("def a(conn):\n    pass\n\n\ndef b(conn):\n    pass\n\n\ndef c(conn):\n    pass\n")
    git(tmp_path, "commit", "-qam", "main adds c")
    git(tmp_path, "checkout", "-q", "work")
    (tmp_path / HUBDB).write_text("def b(conn):\n    pass\n\n\ndef a(conn):\n    return 1\n")
    assert landmines.new_hubdb_defs(tmp_path, "base") == []


def test_no_hubdb_at_the_base_means_nothing_is_new(tmp_path):
    git(tmp_path, "init", "-q", "-b", "base")
    git(tmp_path, "config", "user.email", "t@example.com")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "x.py").write_text("x = 1\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    (tmp_path / "backend").mkdir()
    (tmp_path / HUBDB).write_text("def a(conn):\n    pass\n")
    assert landmines.new_hubdb_defs(tmp_path, "base") == []


def test_the_scheduler_automation_steps_and_vault_rotation_import_no_finance():
    """They reach Finance and the Finance Owner through backend/area_hooks.py (C-5b), and vault_rotate reaches
    Growth's sealed secret through Growth's registration: none imports anything core-imports-app counts."""
    root = Path(__file__).resolve().parents[2]
    for path in ("backend/scheduler.py", "backend/automation_actions.py", "backend/vault_rotate.py"):
        assert landmines.core_imports_app(path, (root / path).read_text(encoding="utf-8")) == [], path


def test_listening_librarian_and_inbound_import_no_finance():
    """They reach the bills address through backend/area_hooks.py, so none of them counts on core-imports-app (C-5d)."""
    root = Path(__file__).resolve().parents[2]
    for path in ("backend/listening.py", "backend/librarian.py", "backend/inbound.py"):
        assert landmines.core_imports_app(path, (root / path).read_text(encoding="utf-8")) == [], path
    assert not (root / "backend/strategy_market.py").exists()


def test_only_the_composition_root_imports_an_app_area():
    """Every Core file reaches Finance, the Finance Owner and Market through backend/area_hooks.py (C-5e) or each
    module's own registrar (A-4, M-2); with Lenses removed, no Core file imports an app area."""
    root = Path(__file__).resolve().parents[2]
    hits = {}
    for file in sorted((root / "backend").rglob("*.py")):
        path = file.relative_to(root).as_posix()
        if not landmines.core_backend(path):  # core-imports-app's scope
            continue
        if found := landmines.core_imports_app(path, file.read_text(encoding="utf-8")):
            hits[path] = len(found)
    assert hits == {}


# The three state-race rules: each was a bug a model checker found (docs/dev/formal-verification.md).
JOBS = "backend/execution.py"
RELAY = "relay-rs/src/gateway.rs"
LIVE = "web/src/live/stream.ts"


@pytest.mark.parametrize(
    ("rule", "path", "bad", "good"),
    [
        (
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute("UPDATE jobs SET state=? WHERE message_id=?", (state, mid))\n',
            'c.execute("UPDATE jobs SET state=? WHERE message_id=? AND attempt_id=?", (state, mid, aid))\n',
        ),
        (
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute(\n    "UPDATE jobs SET state=?,attempt_id=? "\n    "WHERE message_id=?",\n    (s, aid, mid),\n)\n',
            'c.execute("UPDATE jobs SET state=?,attempt_id=? WHERE id=?", (s, aid, job_id))\n',
        ),
        (
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute(f"UPDATE jobs SET state=\'canceled\' WHERE message_id IN ({marks})", ids)\n',
            'c.execute(f"UPDATE jobs SET state=\'canceled\' WHERE attempt_id=? AND message_id IN ({marks})", ids)\n',
        ),
        (
            "jobs-update-by-message-without-attempt",
            "backend/migrations/20990101000000_jobs.sql",
            "UPDATE jobs\n  SET state = 'queued'\n  WHERE message_id = 'm1';\n",
            "UPDATE jobs SET state = 'queued' WHERE id = 'j1';\nSELECT * FROM jobs WHERE message_id = 'm1';\n",
        ),
        (
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute("UPDATE jobs SET state=\'canceled\' WHERE message_id=? AND state IN (\'queued\',\'input\')", (m,))\n',
            'c.execute("UPDATE jobs SET state=\'canceled\' WHERE message_id=? AND state=\'queued\'", (m,))\n',
        ),
        (
            "relay-single-header-get",
            RELAY,
            '    let chain = headers\n        .get("x-forwarded-for")\n        .and_then(|h| h.to_str().ok());\n',
            '    let chain = headers\n        .get_all("x-forwarded-for")\n        .iter();\n',
        ),
        (
            "relay-single-header-get",
            RELAY,
            '    let connection = headers.get("Connection").and_then(|v| v.to_str().ok());\n',
            '    let host = headers.get("host").and_then(|v| v.to_str().ok());\n',
        ),
        (
            "relay-single-header-get",
            RELAY,
            "    let connection = headers.get(header::CONNECTION);\n",
            "    for value in headers.get_all(header::CONNECTION) {}\n",
        ),
        (
            "live-timer-reassigned-uncleared",
            LIVE,
            "  source.onerror = () => {\n    down(source);\n    retryTimer = setTimeout(connect, wait);\n  };\n",
            "  source.onerror = () => {\n    clearTimeout(retryTimer);\n    retryTimer = setTimeout(connect, wait);\n  };\n",
        ),
        (
            "live-timer-reassigned-uncleared",
            LIVE,
            "  if (reconnect && !es) retryTimer = setTimeout(connect, 5000);\n",
            "  clearTimeout(restartTimer);\n  restartTimer = window.setTimeout(connect, RESTART_MS);\n",
        ),
        (
            "live-timer-reassigned-uncleared",
            LIVE,
            "  offlineTimer = window.setTimeout(goOffline, OFFLINE_MS);\n",
            "  const once = setTimeout(goOffline, OFFLINE_MS);\n",
        ),
    ],
)
def test_each_state_race_rule_finds_its_bad_case_and_not_its_good_one(rule, path, bad, good):
    assert hits(path, bad).get(rule) == 1
    assert rule not in hits(path, good)


def test_jobs_update_rule_reads_sql_not_prose_and_only_shipped_backend_code():
    prose = '"""UPDATE jobs SET state=? WHERE message_id=? is the bug this module avoids."""\n# UPDATE jobs WHERE message_id=?\n'
    assert "jobs-update-by-message-without-attempt" not in hits(JOBS, prose)
    sql = 'c.execute("UPDATE jobs SET state=? WHERE message_id=?", (s, m))\n'
    assert "jobs-update-by-message-without-attempt" not in hits("backend/tests/test_execution.py", sql)
    assert "jobs-update-by-message-without-attempt" not in hits("clients/thing.py", sql)


def test_jobs_update_rule_names_the_line_each_statement_starts_on():
    text = 'x = 1\nc.execute(\n    "UPDATE jobs SET state=? "\n    "WHERE message_id=?",\n    (s, m),\n)\n'
    assert landmines.hits_in(JOBS, text, landmines.RULES)["jobs-update-by-message-without-attempt"][0][0] == 3


def test_jobs_update_rule_counts_each_statement_of_a_multi_statement_string():
    text = '"""\nUPDATE jobs SET held=1 WHERE message_id=NEW.id;\nUPDATE jobs SET held=0 WHERE id=NEW.id;\nUPDATE jobs SET x=1 WHERE message_id=?;\n"""\nX = 1\n'
    # a module docstring is prose; the same text assigned to a name is SQL
    assert "jobs-update-by-message-without-attempt" not in hits(JOBS, text)
    assert hits(JOBS, "TRIGGER = " + text).get("jobs-update-by-message-without-attempt") == 2


@pytest.mark.parametrize(
    ("rule", "path", "bad", "good"),
    [
        (  # a qualified column is the same key
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute("UPDATE jobs SET state=\'completed\' WHERE jobs.message_id=?", (m,))\n',
            'c.execute("UPDATE jobs SET state=\'completed\' WHERE jobs.message_id=? AND jobs.attempt_id=?", (m, a))\n',
        ),
        (  # an attempt predicate that also admits other rows is no guard
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute("UPDATE jobs SET state=? WHERE message_id=? AND (attempt_id=? OR attempt_id IS NULL)", (s, m, a))\n',
            'c.execute("UPDATE jobs SET state=? WHERE (message_id=?) AND (attempt_id=?)", (s, m, a))\n',
        ),
        (  # nor is one an OR arm steps around
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute("UPDATE jobs SET state=? WHERE message_id=? AND attempt_id=? OR message_id=?", (s, m, a, m))\n',
            'c.execute("UPDATE jobs SET state=? WHERE message_id=? AND attempt_id IS ?", (s, m, a))\n',
        ),
        (  # an attempt named only in a comment
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute("UPDATE jobs SET state=\'completed\' WHERE message_id=? -- attempt_id is unavailable", (m,))\n',
            'c.execute("UPDATE jobs SET state=\'completed\' WHERE message_id=? AND attempt_id=? -- the owner", (m, a))\n',
        ),
        (  # queued only when every row it can touch is queued
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute("UPDATE jobs SET state=? WHERE message_id=? AND (state=\'queued\' OR state=\'running\')", (s, m))\n',
            'c.execute("UPDATE jobs SET state=? WHERE state = \'queued\' AND message_id=?", (s, m))\n',
        ),
        (  # a trigger's NEW.message_id is the value, not the key
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute("UPDATE jobs SET held=1 WHERE j.message_id=NEW.id")\n',
            'c.execute("UPDATE jobs SET held=1 WHERE id=NEW.message_id")\n',
        ),
        (  # a subquery's message_id keys the subquery, not the update
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute("UPDATE jobs SET held=0 WHERE (message_id=? OR id=?)", (m, j))\n',
            'c.execute("UPDATE jobs SET held=0 WHERE id=? AND EXISTS(SELECT 1 FROM jobs o WHERE o.message_id=?)", (j, m))\n',
        ),
        (  # a semicolon inside a literal does not end the statement; a whole parenthesised AND still guards
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute("UPDATE jobs SET error=\'retry; later\' WHERE message_id=?", (m,))\n',
            'c.execute("UPDATE jobs SET state=? WHERE (message_id=? AND attempt_id=?)", (s, m, a))\n',
        ),
        (  # a -- inside a literal is text, not a comment that hides the WHERE; a quoted attempt column still guards
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute("UPDATE jobs SET error=\'-- retry\' WHERE message_id=?", (m,))\n',
            'c.execute(\'UPDATE jobs SET state=? WHERE "message_id"=? AND "attempt_id"=?\', (s, m, a))\n',
        ),
        (  # a quoted message column is the same key
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute(\'UPDATE jobs SET state=? WHERE "jobs"."message_id"=?\', (s, m))\n',
            'c.execute(\'UPDATE jobs SET state=? WHERE "jobs"."message_id"=? AND "jobs"."attempt_id"=?\', (s, m, a))\n',
        ),
        (  # a clear inside a block comment never runs
            "live-timer-reassigned-uncleared",
            LIVE,
            "  /*\n  clearTimeout(retryTimer);\n  */\n  retryTimer = setTimeout(connect, wait);\n",
            "  /* the old timer goes first */\n  clearTimeout(retryTimer);\n  retryTimer = setTimeout(connect, wait);\n",
        ),
        (  # the quoted table is the same table; a parenthesis inside a literal opens no subquery
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute(\'UPDATE "jobs" SET state=? WHERE message_id=?\', (s, m))\n',
            'c.execute(\'UPDATE "jobs_archive" SET state=? WHERE message_id=?\', (s, m))\n',
        ),
        (
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute("UPDATE jobs SET held=0 WHERE EXISTS (SELECT \'(\') AND message_id=?", (m,))\n',
            'c.execute("UPDATE jobs SET held=0 WHERE EXISTS (SELECT \'(\') AND message_id=? AND attempt_id=?", (m, a))\n',
        ),
        (  # a row compared with itself checks no caller's attempt; a WHERE inside a literal is text
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute("UPDATE jobs SET state=? WHERE message_id=? AND attempt_id=attempt_id", (s, m))\n',
            'c.execute("UPDATE jobs SET error=\'WHERE\' WHERE message_id=? AND attempt_id=?", (m, a))\n',
        ),
        (
            "jobs-update-by-message-without-attempt",
            JOBS,
            'c.execute("UPDATE jobs SET error=\'WHERE\' WHERE message_id=?", (m,))\n',
            'c.execute("UPDATE jobs SET state=? WHERE message_id=? AND jobs.attempt_id = ?", (s, m, a))\n',
        ),
        (  # an await between the clear and the assignment lets another call set its own timer in the gap
            "live-timer-reassigned-uncleared",
            LIVE,
            "  clearTimeout(retryTimer);\n  await prepare();\n  retryTimer = setTimeout(connect, wait);\n",
            "  await prepare();\n  clearTimeout(retryTimer);\n  retryTimer = setTimeout(connect, wait);\n",
        ),
        (  # a Rust block comment is documentation, not a header read
            "relay-single-header-get",
            RELAY,
            "    let connection = headers.get(header::CONNECTION);\n",
            "    /*\n    headers.get(header::CONNECTION)\n    */\n    let connection = headers.get_all(header::CONNECTION);\n",
        ),
        (  # a clear covers the next assignment only
            "live-timer-reassigned-uncleared",
            LIVE,
            "  clearTimeout(retryTimer);\n  retryTimer = setTimeout(first, wait);\n  retryTimer = setTimeout(second, wait);\n",
            "  clearTimeout(retryTimer);\n  retryTimer = setTimeout(first, wait);\n  clearTimeout(retryTimer);\n  retryTimer = setTimeout(second, wait);\n",
        ),
        (  # rustfmt wraps a long call
            "relay-single-header-get",
            RELAY,
            "    let connection = headers.get(\n        header::CONNECTION,\n    );\n",
            "    let connection = headers.get_all(\n        header::CONNECTION,\n    );\n",
        ),
        (
            "relay-single-header-get",
            RELAY,
            '    let chain = request.headers().get(\n        "x-forwarded-for"\n    );\n',
            '    let chain = request.headers().get(\n        "x-request-id"\n    );\n',
        ),
        (  # a clear that may not run
            "live-timer-reassigned-uncleared",
            LIVE,
            "  if (reset) clearTimeout(retryTimer);\n  retryTimer = setTimeout(connect, wait);\n",
            "  clearTimeout(retryTimer);\n  if (reset) wait = 0;\n  retryTimer = setTimeout(connect, wait);\n",
        ),
        (
            "live-timer-reassigned-uncleared",
            LIVE,
            "  if (reset) {\n    clearTimeout(retryTimer);\n  }\n  retryTimer = setTimeout(connect, wait);\n",
            "  if (reset) {\n    clearTimeout(retryTimer);\n    retryTimer = setTimeout(connect, wait);\n  }\n",
        ),
        (  # an assignment wrapped after the equals sign
            "live-timer-reassigned-uncleared",
            LIVE,
            "  retryTimer =\n    setTimeout(connect, wait);\n",
            "  clearTimeout(retryTimer);\n  retryTimer =\n    setTimeout(connect, wait);\n",
        ),
    ],
)
def test_each_state_race_rule_finds_the_spellings_review_found(rule, path, bad, good):
    assert hits(path, bad).get(rule) == 1
    assert rule not in hits(path, good)


def test_a_wrapped_hit_is_reported_on_the_line_it_starts():
    relay = "fn f() {\n    let c = headers.get(\n        header::CONNECTION,\n    );\n}\n"
    assert landmines.hits_in(RELAY, relay, landmines.RULES)["relay-single-header-get"][0][0] == 2
    live = "x();\nretryTimer =\n  setTimeout(connect, wait);\n"
    assert landmines.hits_in(LIVE, live, landmines.RULES)["live-timer-reassigned-uncleared"][0][0] == 2


def test_relay_rule_reads_only_relay_source_and_not_comments():
    line = '    let c = headers.get("connection");\n'
    assert "relay-single-header-get" not in hits("runner-rs/src/main.rs", line)
    assert "relay-single-header-get" not in hits(RELAY, '    // headers.get("connection") reads only the first\n')


def test_live_timer_rule_reads_only_the_live_folder_and_not_comments():
    line = "  retryTimer = setTimeout(connect, wait);\n"
    assert "live-timer-reassigned-uncleared" not in hits("web/src/features/calls/session.ts", line)
    assert "live-timer-reassigned-uncleared" not in hits(LIVE, "  // retryTimer = setTimeout(connect, wait);\n")
    assert "live-timer-reassigned-uncleared" not in hits("web/src/live/stream.test.ts", line)


def test_live_timer_rule_needs_the_clear_of_the_same_timer():
    text = "  clearTimeout(restartTimer);\n  retryTimer = setTimeout(connect, wait);\n"
    assert hits(LIVE, text).get("live-timer-reassigned-uncleared") == 1


def test_live_timer_rule_wants_the_clear_close_to_the_assignment():
    far = "  clearTimeout(retryTimer);\n  a();\n  b();\n  c();\n  d();\n  retryTimer = setTimeout(connect, wait);\n"
    assert hits(LIVE, far).get("live-timer-reassigned-uncleared") == 1
    near = "  clearTimeout(retryTimer);\n  a();\n  retryTimer = setTimeout(connect, wait);\n"
    assert "live-timer-reassigned-uncleared" not in hits(LIVE, near)


WEB = "web/src/features/notes/load.ts"
SQL = "backend/notes.py"
PANEL = "web/src/features/notes/NotesPanel.tsx"
PERF_RULES = ("no-eager-glob", "no-wide-select-star", "no-volatile-use-actor")


@pytest.mark.parametrize(
    ("rule", "path", "bad", "good"),
    [
        (
            "no-eager-glob",
            WEB,
            "const all = import.meta.glob('/src/features/*/panel.ts', { eager: true });\n",
            "const all = import.meta.glob('/src/features/*/panel.ts');\n",
        ),
        (
            "no-eager-glob",
            WEB,
            "const all = import.meta.glob<Record<string, unknown>>(\n  ['/src/*/actions.ts', '!/src/x/actions.ts'],\n"
            "  {\n    import: 'default',\n    eager: true,\n  },\n);\n",
            "const near = import.meta.glob<Record<string, unknown>>(['/src/search/people.ts', '/src/search/pages.ts'], "
            "{ eager: true });\n",
        ),
        (
            "no-eager-glob",
            WEB,
            "const icons = import.meta.glob('/src/icons/**/*.{svg,png}', { eager: true, query: '?url' });\n",
            "const icons = import.meta.glob('/src/icons/**/*.{svg,png}', { eager: false });\n",
        ),
        (
            "no-eager-glob",
            WEB,
            "const one = import.meta.glob(['/src/features/notes/a.ts', '/src/features/[ab]*/b.ts'], { eager: true });\n",
            "const one = import.meta.glob(['/src/features/notes/a.ts', '!/src/features/*/b.ts'], { eager: true });\n",
        ),
        (
            "no-wide-select-star",
            SQL,
            'rows = c.execute("SELECT * FROM messages WHERE conversation_id=?", (cid,))\n',
            'rows = c.execute("SELECT id, sender_id, created_at FROM messages WHERE conversation_id=?", (cid,))\n',
        ),
        (
            "no-wide-select-star",
            SQL,
            'row = c.execute("SELECT DISTINCT * FROM tasks WHERE id=?", (tid,))\n',
            'row = c.execute("SELECT DISTINCT * FROM task_tags WHERE task_id=?", (tid,))\n',
        ),
        (
            "no-wide-select-star",
            SQL,
            'rows = c.execute("SELECT j.id AS job_id, m.* FROM jobs j JOIN messages m ON m.id=j.message_id")\n',
            'rows = c.execute("SELECT j.*, m.id AS message_id FROM jobs j JOIN messages m ON m.id=j.message_id")\n',
        ),
        (
            "no-wide-select-star",
            SQL,
            'q = f"SELECT tasks.* FROM {VISIBLE} tasks JOIN task_tags tt ON tt.task_id=tasks.id WHERE tt.tag=?"\n',
            'q = f"SELECT tt.* FROM {VISIBLE} tasks JOIN task_tags tt ON tt.task_id=tasks.id WHERE tt.tag=?"\n',
        ),
        (
            "no-wide-select-star",
            SQL,
            "q = (\n    \"SELECT f.*, p.cadence FROM pages p \"\n    \"JOIN bot_files AS f ON f.id=p.file_id WHERE p.file_id=?\"\n)\n",
            "q = (\n    \"SELECT p.*, f.title FROM pages p \"\n    \"JOIN bot_files AS f ON f.id=p.file_id WHERE p.file_id=?\"\n)\n",
        ),
        (
            "no-wide-select-star",
            SQL,
            "q = 'select rowid, * from \"fin_feed_txns\" where money_account_id=?'\n",
            "q = 'select count(*), max(txn_date) from fin_feed_txns where money_account_id=?'\n",
        ),
        (
            "no-wide-select-star",
            SQL,
            'q = "SELECT id FROM jobs WHERE message_id IN (SELECT * FROM messages WHERE kind=?)"\n',
            'q = "SELECT * FROM jobs WHERE message_id IN (SELECT id FROM messages WHERE kind=?)"\n',
        ),
        (
            "no-volatile-use-actor",
            PANEL,
            "  const who = useActor(note.author_id);\n",
            "  const who = useActorIdentity(note.author_id);\n",
        ),
        (
            "no-volatile-use-actor",
            "web/src/conversation/Header.tsx",
            "  const agents = useActors().filter((a) => a.kind === 'agent');\n",
            "  const count = useActorCount();\n",
        ),
    ],
)
def test_each_performance_rule_finds_its_bad_case_and_not_its_good_one(rule, path, bad, good):
    assert hits(path, bad).get(rule) == 1
    assert rule not in hits(path, good)


def test_eager_glob_rule_skips_tooling_tests_comments_and_other_folders():
    line = "const all = import.meta.glob('/src/features/*/actions.ts', { eager: true });\n"
    assert hits(WEB, line).get("no-eager-glob") == 1
    for path in ("web/src/actions/all.ts", "web/src/features/notes/load.test.ts", "web/scripts/gen.ts", "e2e/x.ts"):
        assert "no-eager-glob" not in hits(path, line), path
    assert "no-eager-glob" not in hits(WEB, "// " + line)
    assert "no-eager-glob" not in hits(WEB, "/* old:\n" + line + "*/\n")


def test_eager_glob_rule_reads_a_slash_star_in_a_glob_path_as_text_not_a_comment():
    text = (
        "const near = import.meta.glob(['/src/search/people.ts'], { eager: true });\n"
        "const far = import.meta.glob('/src/features/*/search.ts', { eager: true });\n"
        "/** The providers on hand now. */\n"
        "export const lazy = import.meta.glob('/src/*/actions.ts', { eager: true }); // and */ here\n"
    )
    assert [n for n, _ in landmines.hits_in(WEB, text, landmines.RULES)["no-eager-glob"]] == [2, 4]


def test_eager_glob_rule_reports_the_line_the_glob_starts_on_and_a_ban_fails_any_hit():
    text = "const x = 1;\nconst all = import.meta.glob(\n  '/src/features/*/panel.ts',\n  { eager: true },\n);\n"
    found = landmines.hits_in(WEB, text, landmines.RULES)
    assert found["no-eager-glob"] == [(2, "const all = import.meta.glob(")]
    problems = landmines.compare({WEB: dict(found)}, {})
    assert len(problems) == 1 and problems[0].startswith("no-eager-glob: ") and "startup bundle" in problems[0]


def test_wide_select_rule_reads_sql_not_prose_and_only_shipped_backend_code():
    prose = '"""SELECT * FROM messages reads the body of every row."""\n# SELECT * FROM tasks\nX = 1\n'
    assert "no-wide-select-star" not in hits(SQL, prose)
    sql = 'c.execute("SELECT * FROM bot_files WHERE id=?", (fid,))\n'
    for path in ("backend/tests/test_notes.py", "backend/migrations/20260101000000_x.py", "clients/x.py"):
        assert "no-wide-select-star" not in hits(path, sql), path
    assert "no-wide-select-star" not in hits(SQL, 'c.execute("SELECT * FROM tasks_archive WHERE id=?", (t,))\n')
    assert "no-wide-select-star" not in hits(SQL, 'c.execute("SELECT * FROM jobs WHERE note=\'FROM tasks\'")\n')


def test_wide_select_rule_resolves_each_alias_to_its_own_table():
    tasks_alias = 'q = "SELECT a.* FROM tasks t JOIN attempts a ON a.task_id=t.id"\n'
    assert "no-wide-select-star" not in hits(SQL, tasks_alias)
    renamed = 'q = "SELECT tasks.* FROM jobs tasks WHERE tasks.id=?"\n'
    assert "no-wide-select-star" not in hits(SQL, renamed)
    star_over_join = 'q = "SELECT * FROM jobs j JOIN messages m ON m.id=j.message_id"\n'
    assert hits(SQL, star_over_join).get("no-wide-select-star") == 1


def test_wide_select_rule_counts_one_hit_per_line_and_each_union_part():
    union = 'q = "SELECT f.* FROM bot_files f WHERE f.a=? UNION SELECT f.* FROM bot_files f WHERE f.b=?"\n'
    assert hits(SQL, union).get("no-wide-select-star") == 1
    two = 'q = """\nSELECT m.* FROM messages m WHERE m.id=?;\nSELECT * FROM tasks WHERE id=?;\n"""\n'
    assert [n for n, _ in landmines.hits_in(SQL, two, landmines.RULES)["no-wide-select-star"]] == [2, 3]


def test_volatile_actor_rule_reads_only_features_and_conversation_code():
    line = "  const who = useActor(id);\n"
    for path in ("web/src/shell/Header.tsx", "web/src/data/directory.ts", "web/src/features/notes/Panel.test.tsx"):
        assert "no-volatile-use-actor" not in hits(path, line), path
    assert "no-volatile-use-actor" not in hits(PANEL, "import { useActor, useActors } from '@/data/directory';\n")
    assert "no-volatile-use-actor" not in hits(PANEL, "  // useActor(id) draws on every turn\n")
    assert "no-volatile-use-actor" not in hits(PANEL, "  const who = directory.useActor(id);\n")


def test_a_new_volatile_actor_call_above_the_baseline_fails_and_says_what_to_use():
    found = landmines.hits_in(PANEL, "const a = useActor(x);\nconst b = useActor(y);\n", landmines.RULES)
    problems = landmines.compare({PANEL: dict(found)}, {PANEL: {"no-volatile-use-actor": 1}})
    assert len(problems) == 1 and "has 2, its baseline allows 1" in problems[0] and "useActorIdentity" in problems[0]


def test_the_real_performance_counts_equal_their_baselines():
    rules = [landmines.BY_ID[rule] for rule in PERF_RULES]
    found = landmines.counts_of(landmines.scan(rules))
    baseline = {
        path: {rule: n for rule, n in counts.items() if rule in PERF_RULES}
        for path, counts in landmines.read_baseline().items()
    }
    assert {p: c for p, c in found.items() if c} == {p: c for p, c in baseline.items() if c}


def test_eager_glob_rule_skips_a_glob_written_inside_a_string():
    text = "const help = \"import.meta.glob('/src/*/x.ts', { eager: true })\";\nconst tip = `import.meta.glob('/src/*/y.ts', { eager: true })`;\n"
    assert "no-eager-glob" not in hits(WEB, text)
    assert hits(WEB, text + "const all = import.meta.glob('/src/*/x.ts', { eager: true });\n").get("no-eager-glob") == 1


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM jobs JOIN messages ON messages.id=jobs.message_id",
        "SELECT * FROM jobs LEFT JOIN messages ON messages.id=jobs.message_id",
        "SELECT * FROM jobs CROSS JOIN tasks WHERE tasks.id=?",
        "SELECT messages.* FROM jobs INNER JOIN messages USING (id)",
    ],
)
def test_wide_select_rule_reads_a_join_keyword_as_a_keyword_not_an_alias(sql):
    assert hits(SQL, f'q = "{sql}"\n').get("no-wide-select-star") == 1


def test_wide_select_rule_keeps_explicit_aliases_after_the_keyword_fix():
    assert (
        hits(SQL, 'q = "SELECT m.* FROM jobs j JOIN messages AS m ON m.id=j.message_id"\n').get("no-wide-select-star")
        == 1
    )
    assert "no-wide-select-star" not in hits(
        SQL, 'q = "SELECT j.* FROM jobs AS j JOIN messages m ON m.id=j.message_id"\n'
    )


def test_volatile_actor_rule_skips_a_call_in_a_trailing_comment_or_a_string():
    assert "no-volatile-use-actor" not in hits(PANEL, "  const who = useActorIdentity(id); // replaces useActor(id)\n")
    assert "no-volatile-use-actor" not in hits(PANEL, "  const hint = \"useActor(id)\";\n  /* useActors() */\n")
    assert hits(PANEL, "  const who = useActor(id); // 'useActor(x)'\n").get("no-volatile-use-actor") == 1


def test_volatile_actor_rule_reads_code_after_a_regex_with_a_backtick_and_inside_template_holes():
    text = (
        "const fenced = /```|~~~/m.test(words);\n"
        "const tag = `by ${useActor(id)?.name ?? `someone`}`;\n"
        "const ratio = a / b; const c = d / e;\n"
        "const el = <b className={x} />;\n"
        "const who = useActor(id);\n"
    )
    assert [n for n, _ in landmines.hits_in(PANEL, text, landmines.RULES)["no-volatile-use-actor"]] == [2, 5]
    assert landmines.volatile_actors(PANEL, "const s = `useActor(${x})`;\n") == []


ARCH_RULES = ("no-new-db-trigger", "no-sqlite-on-event-loop", "no-duplicate-visibility-helper")
MIGRATION_PY = "backend/migrations/20261207000000_sample.py"
MIGRATION_SQL = "backend/migrations/20261207000000_sample.sql"


@pytest.mark.parametrize(
    ("rule", "path", "bad", "good"),
    [
        (
            "no-new-db-trigger",
            MIGRATION_SQL,
            "CREATE TRIGGER t_after AFTER INSERT ON tasks BEGIN SELECT 1; END;\n",
            "-- CREATE TRIGGER t_after AFTER INSERT ON tasks BEGIN SELECT 1; END;\nSELECT 'CREATE TRIGGER';\n",
        ),
        (
            "no-new-db-trigger",
            MIGRATION_SQL,
            "CREATE TEMPORARY TRIGGER IF NOT EXISTS t_tmp BEFORE DELETE ON tasks BEGIN SELECT 1; END;\n",
            "DROP TRIGGER IF EXISTS t_old;\n",
        ),
        (
            "no-new-db-trigger",
            MIGRATION_PY,
            'def up(c):\n    c.execute("CREATE TRIGGER t_x AFTER UPDATE ON jobs BEGIN SELECT 1; END")\n',
            '"""Never add CREATE TRIGGER."""\ndef up(c):\n    # CREATE TRIGGER t_x\n    c.execute("DROP TRIGGER IF EXISTS t_x")\n',
        ),
        (
            "no-new-db-trigger",
            MIGRATION_SQL,
            'CREATE TRIGGER "t_quoted" AFTER INSERT ON tasks BEGIN SELECT 1; END;\n',
            'CREATE TABLE "CREATE TRIGGER" ("CREATE TRIGGER" TEXT);\nSELECT "foo""CREATE TRIGGER" FROM t;\n',
        ),
        (
            "no-new-db-trigger",
            MIGRATION_PY,
            'def up(c, name):\n    c.execute("CREATE " + "TRIGGER " + name + " AFTER INSERT ON tasks BEGIN SELECT 1; END")\n',
            'def up(c):\n    c.execute("CREATE TABLE " + \'"CREATE TRIGGER"\' + " (id INT)")\n',
        ),
        (
            "no-new-db-trigger",
            MIGRATION_PY,
            'def up(c, name):\n    c.execute("CREATE " + f"TEMP TRIGGER {name} AFTER DELETE ON tasks BEGIN SELECT 1; END")\n',
            "def up(a, b):\n    return a + b\n",
        ),
        (
            "no-sqlite-on-event-loop",
            SQL,
            "async  def handle(store):\n    with store.read() as c:\n        return c\n",
            "async def handle(store):\n    def work():\n        with store.read() as c:\n            return c\n    return await asyncio.to_thread(work)\n",
        ),
        (
            "no-sqlite-on-event-loop",
            SQL,
            "async def handle(store):\n    class Local:\n        row = store.read()\n",
            "async def handle(store):\n    class Local:\n        def method(self):\n            with store.read() as c:\n                return c\n",
        ),
        (
            "no-sqlite-on-event-loop",
            SQL,
            "async def handle(deps):\n    with deps.store.transaction() as c:\n        return c\n",
            "async def handle(deps):\n    return await asyncio.to_thread(lambda: deps.store.transaction())\n",
        ),
        (
            "no-sqlite-on-event-loop",
            SQL,
            "async def handle(self):\n    return self.store.mutate(a, b, c)\n",
            "def handle(self):\n    return self.store.mutate(a, b, c)\n",
        ),
        (
            "no-sqlite-on-event-loop",
            SQL,
            "async def handle(request):\n    with request.app.state.store.read_transaction() as c:\n        return c\n",
            "async def handle(store):\n    return await asyncio.to_thread(store.read)\n",
        ),
        (
            "no-duplicate-visibility-helper",
            SQL,
            "class Viewer:\n    pass\n",
            "from .visibility.viewer import Viewer\n",
        ),
        (
            "no-duplicate-visibility-helper",
            SQL,
            "def is_admin(who):\n    return who.role == 'owner'\n",
            "def check_admin(who):\n    return is_admin(who)\n",
        ),
        (
            "no-duplicate-visibility-helper",
            SQL,
            "async def is_direct_human(who):\n    return True\n",
            "# def is_direct_human(who): pass\n",
        ),
    ],
)
def test_each_architecture_ratchet_finds_its_bad_case_and_not_its_good_one(rule, path, bad, good):
    assert hits(path, bad).get(rule) == 1
    assert rule not in hits(path, good)


def test_a_migration_may_replace_a_baseline_trigger_and_add_none():
    drop = "DROP TRIGGER IF EXISTS {0};\n"
    create = "CREATE TRIGGER {0} AFTER UPDATE OF id ON attempts BEGIN SELECT 1; END;\n"
    kept, new = "read_deps_attempt_update", "read_deps_attempt_new"

    def found(sql, name=kept, path=MIGRATION_SQL):
        return hits(path, sql.format(name)).get("no-new-db-trigger", 0)

    assert found(drop + create) == 0
    assert found(create) == 1, "not dropped first"
    assert found(create + drop) == 1, "dropped only after"
    assert found("-- " + drop + create) == 1, "the drop is a comment"
    assert found(drop + create + create) == 1, "one drop covers one trigger"
    assert found(drop + create, new) == 1, "a name baseline.sql does not have"
    assert found(drop.format(kept) + create, new) == 1, "another trigger dropped"
    assert found(drop + create.replace("CREATE", "CREATE TEMP")) == 1, "a temporary trigger replaces none"
    assert found(drop + create, path="backend/migrations/baseline.sql") == 1, "baseline.sql exempts none of its own"
    assert (
        found(
            'def up(c):\n    c.execute("' + drop.strip() + '")\n    c.execute("' + create.strip() + '")\n',
            path=MIGRATION_PY,
        )
        == 1
    )


def test_architecture_ratchet_scopes_and_no_install_closure_ban():
    assert landmines.BY_ID["no-install-closure"].mode == "ban"
    # no-new-db-trigger only scans backend/migrations/
    assert "no-new-db-trigger" not in hits(
        "backend/store.py", 'c.execute("CREATE TRIGGER x ON y BEGIN SELECT 1; END")\n'
    )
    assert "no-new-db-trigger" not in hits("backend/migrations/tests/test_m.py", 'c.execute("CREATE TRIGGER x ON y")\n')
    # no-sqlite-on-event-loop only scans shipped backend Python
    bad_async = "async def f(store):\n    with store.read() as c:\n        return c\n"
    for path in ("backend/tests/test_x.py", "clients/x.py", "scripts/x.py"):
        assert "no-sqlite-on-event-loop" not in hits(path, bad_async), path
    # no-duplicate-visibility-helper exempts backend/visibility/, backend/auth.py, backend/teammate_access.py, and tests
    bad_vis = "class Viewer:\n    pass\ndef is_admin(w):\n    pass\ndef is_direct_human(w):\n    pass\n"
    for path in (
        "backend/visibility/viewer.py",
        "backend/auth.py",
        "backend/teammate_access.py",
        "backend/tests/test_vis.py",
        "clients/x.py",
    ):
        assert "no-duplicate-visibility-helper" not in hits(path, bad_vis), path
    assert hits(SQL, bad_vis).get("no-duplicate-visibility-helper") == 3


def test_the_real_architecture_ratchet_counts_equal_their_baselines():
    rules = [landmines.BY_ID[rule] for rule in ARCH_RULES]
    found = landmines.counts_of(landmines.scan(rules))
    baseline = {
        path: {rule: n for rule, n in counts.items() if rule in ARCH_RULES}
        for path, counts in landmines.read_baseline().items()
    }
    assert {p: c for p, c in found.items() if c} == {p: c for p, c in baseline.items() if c}


@pytest.mark.parametrize(
    ("rule", "path", "bad", "good"),
    [
        (
            "no-time-machine-with-api",
            PY,
            "import time_machine\ndef test_x(api):\n    with time_machine.travel('2026-10-26T12:00:00Z', tick=False):\n        api.get('/x')\n",
            "def test_x(api, monkeypatch):\n    monkeypatch.setattr(H, 'now', lambda: '2026-10-26T12:00:00Z')\n    api.get('/x')\n",
        ),
        (
            "no-time-machine-with-api",
            PY,
            "def test_y(api, time_machine):\n    time_machine.move_to('2026-10-26T12:00:00Z', tick=False)\n",
            "def test_y(time_machine):\n    time_machine.move_to('2026-10-26T12:00:00Z', tick=False)\n",
        ),
        (
            "rust-test-script-write",
            "runner-rs/src/hosts/codex.rs",
            "#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() {\n        std::fs::write(&p, '#!/bin/sh\\n').unwrap();\n        std::fs::set_permissions(&p, perms).unwrap();\n    }\n}\n",
            "#[cfg(test)]\nmod tests {\n    #[test]\n    fn t() {\n        crate::util::write_script(&p, '#!/bin/sh\\n');\n    }\n}\n",
        ),
        (
            "no-multiline-bol-whitespace-regex",
            "backend/mail_parse.py",
            "import re\nUNSUB = re.compile(r'(?im)^\\s*unsubscribe\\s*:\\s*(\\S+)')\n",
            "import re\nUNSUB = re.compile(r'(?im)^[^\\S\\n]*unsubscribe\\s*:\\s*(\\S+)')\n",
        ),
        (
            "no-multiline-bol-whitespace-regex",
            "backend/mail_parse.py",
            "import re\nR = re.compile(r'^\\s+foo', re.MULTILINE)\n",
            "import re\nR = re.compile(r'^\\s+foo')\n",
        ),
        (
            "or-assert",
            PY,
            "def test_x():\n    assert status == 200 or status == 201\n",
            "def test_x():\n    assert status == 200\n",
        ),
        (
            "count-tolerance",
            PY,
            "def test_x():\n    assert abs(more - steps) <= 5\n",
            "def test_x():\n    assert more == steps\n",
        ),
        (
            "no-unreasoned-skip",
            PY,
            "@pytest.mark.skip\ndef test_x():\n    pass\n",
            "@pytest.mark.skip(reason='requires docker daemon')\ndef test_x():\n    pass\n",
        ),
        (
            "no-unreasoned-skip",
            PY,
            "@pytest.mark.skipif(True)\ndef test_x():\n    pass\n",
            "@pytest.mark.skipif(True, reason='linux only')\ndef test_x():\n    pass\n",
        ),
        (
            "no-unreasoned-skip",
            "runner-rs/src/foo.rs",
            "#[test]\n#[ignore]\nfn slow() {}\n",
            "#[test]\n#[ignore = 'requires docker']\nfn slow() {}\n",
        ),
        (
            "no-env-sniff",
            "backend/thing.py",
            "import os\nif os.environ.get('PYTEST_CURRENT_TEST'):\n    pass\n",
            "import os\n# PYTEST_CURRENT_TEST is never checked here\nif os.environ.get('TICO_MODE'):\n    pass\n",
        ),
        (
            "no-silent-deadline-poll",
            PY,
            "import time\ndef test_x():\n    deadline = time.monotonic() + 5\n    while time.monotonic() < deadline:\n        if ready():\n            break\n    print('done')\n",
            "import time\ndef test_x():\n    deadline = time.monotonic() + 5\n    while time.monotonic() < deadline:\n        if ready():\n            break\n    assert ready(), 'never became ready'\n",
        ),
        (
            "no-ephemeral-port-race",
            PY,
            "import socket\ndef free_port():\n    with socket.socket() as s:\n        s.bind(('127.0.0.1', 0))\n        return s.getsockname()[1]\n",
            "import socket\ndef serve_bound():\n    with socket.socket() as s:\n        s.bind(('127.0.0.1', 0))\n        port = s.getsockname()[1]\n        serve(s, port)\n",
        ),
        (
            "no-e2e-wait-or-animated-screenshot",
            "web/e2e/journeys.ts",
            "await page.screenshot({ path: 'a.png' });\n",
            "await page.screenshot({ path: 'a.png', animations: 'disabled' });\n",
        ),
        (
            "no-e2e-wait-or-animated-screenshot",
            "web/e2e/journeys.ts",
            "await page.waitForTimeout(300);\n",
            "await expect(page.getByText('Ready')).toBeVisible();\n",
        ),
        (
            "unseamed-clock",
            PY,
            "from datetime import datetime, timezone\ndef test_x():\n    now = datetime.now(timezone.utc)\n",
            "from datetime import datetime, timezone\ndef test_x(monkeypatch):\n    now = datetime.now(timezone.utc)\n",
        ),
        (
            "no-setpgid-in-runner-hosts",
            "runner-rs/src/hosts/mod.rs",
            "unsafe { libc::setpgid(0, 0); }\n",
            "unsafe { libc::setsid(); }\n",
        ),
    ],
)
def test_each_regression_guard_rule_finds_its_bad_case_and_not_its_good_one(rule, path, bad, good):
    assert hits(path, bad).get(rule) == 1
    assert rule not in hits(path, good)


@pytest.mark.parametrize("report", ("print(s)", "log(s)", "print('bound', str(s))", "logger.info('bound %s', s)"))
def test_printing_or_logging_a_port_probe_does_not_count_as_serving_on_it(report):
    probe = (
        "import socket\ndef free_port():\n    with socket.socket() as s:\n        s.bind(('127.0.0.1', 0))\n"
        f"        {report}\n        return s.getsockname()[1]\n"
    )
    assert hits(PY, probe).get("no-ephemeral-port-race") == 1
    assert "no-ephemeral-port-race" not in hits(PY, probe.replace(report, f"{report}; print(serve(s))"))


def test_deleted_test_reasons_uses_merge_base_not_diverged_tip(tmp_path):
    """A test added on main after the branch point must not be reported as deleted on a behind-main branch."""
    git = lambda *args: subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True)
    git("init", "-q", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    test_file = tmp_path / "backend/tests/test_demo.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_old():\n    assert True\n")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    git("checkout", "-q", "-b", "feature")
    (tmp_path / "backend/tests/test_feature.py").write_text("def test_feat():\n    assert True\n")
    git("add", ".")
    git("commit", "-q", "-m", "feature")
    git("checkout", "-q", "main")
    test_file.write_text("def test_old():\n    assert True\n\ndef test_added_on_main():\n    assert True\n")
    git("add", ".")
    git("commit", "-q", "-m", "main adds test")
    git("checkout", "-q", "feature")
    assert landmines.deleted_test_reasons(tmp_path, "main") == []


def test_no_unscoped_trace_callback_finds_bare_callback_and_allows_recorder():
    assert hits(PY, "c.set_trace_callback(seen.append)\n").get("no-unscoped-trace-callback") == 1
    assert "no-unscoped-trace-callback" not in hits(
        PY, "c.set_trace_callback(recorder(seen))\nc.set_trace_callback(None)\n"
    )
