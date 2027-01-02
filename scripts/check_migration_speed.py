"""Time candidate migrations on a disposable, large synthetic company in the release product check."""

import argparse
import os
import sqlite3
import subprocess
import uuid
from contextlib import closing
from pathlib import Path

FIXTURE_MIB = 13_161  # 13.8 GB on disk before migrating
BUDGET_SECONDS = 60
BATCH = 10_000
FIXTURE = Path("/data/migration-speed.sqlite")
# Fill the tables that carry conversation and run history. The indexed columns and relationships matter as
# much as the bytes: the inbox's partial indexes, for instance, need addressed deliveries and unread threads.
ROWS = (
    """
    INSERT INTO conversations (id, kind, subject, scope, created_at, last_message_at, last_unread_seq)
    SELECT printf('thread-%012d', n/20), 'thread', 'Project discussion', 'thread', at, at, n+1
    FROM fixture_rows WHERE n%20=0
    """,
    """
    INSERT INTO thread_followers (id, thread_id, actor, last_read_seq, created_at, updated_at)
    SELECT printf('follow-%012d', n), printf('thread-%012d', n/20), printf('human:%d', n%73), n, at, at
    FROM fixture_rows WHERE n%5=0
    """,
    """
    INSERT INTO messages (id, conversation_id, sender_id, kind, body, refs, created_at, seq, origin_id)
    SELECT printf('message-%012d', n), printf('thread-%012d', n/20),
           CASE WHEN n%8=0 THEN 'keeper' ELSE printf('bot:%d', n%47) END,
           'say', printf('%.*c Project update %d', 400+n%1000, 'x', n),
           json_object('task', printf('task-%d', n/50), 'instructions', n%2+1), at, n+1,
           printf('fixture-%d@local', n)
    FROM fixture_rows
    """,
    """
    INSERT INTO message_deliveries (id, message_id, thread_id, root_id, recipient, reason, mode, state, created_at, updated_at)
    SELECT printf('delivery-%012d', n), printf('message-%012d', n), printf('thread-%012d', n/20),
           printf('thread-%012d', n/20), printf('human:%d', n%73), 'addressed', 'queue', 'delivered', at, at
    FROM fixture_rows WHERE n%4<>0
    """,
    """
    INSERT INTO attempts (id, bot_id, state, created_at, started_at, finished_at, settled_at, final_text)
    SELECT printf('attempt-%012d', n/10), printf('bot:%d', n%47), 'completed', at, at, at, at, 'Checked the update.'
    FROM fixture_rows WHERE n%10=0
    """,
    """
    INSERT INTO attempt_events (attempt_id, seq, kind, payload, created_at)
    SELECT printf('attempt-%012d', n/10), n%10, 'delta',
           json_object('text', printf('%.*c Ran the check %d', 100+n%1100, 'x', n)), at
    FROM fixture_rows
    """,
    """
    INSERT INTO events (id, created_at, actor, action, target, detail)
    SELECT printf('event-%012d', n), at, printf('bot:%d', n%47),
           CASE WHEN n%20=0 THEN 'cloud_machine.base_moved' ELSE 'task.moved' END,
           printf('task-%d', n/50), json_object('note', printf('%.*c', 150+n%200, 'x'))
    FROM fixture_rows
    """,
    """
    INSERT INTO history_events (id, subject_type, subject_id, actor_id, kind, note, created_at)
    SELECT printf('history-%012d', n), 'task', printf('task-%d', n/50), printf('bot:%d', n%47),
           'move', 'Reviewed the project update.', at
    FROM fixture_rows WHERE n%4=0
    """,
)


def populate(path, size_mib):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("CREATE TEMP TABLE fixture_rows(n INTEGER PRIMARY KEY, at TEXT NOT NULL)")
        first = 0
        while path.stat().st_size < size_mib * 1024**2:
            with conn:
                conn.execute("DELETE FROM fixture_rows")
                conn.execute(
                    """
                    INSERT INTO fixture_rows
                    WITH RECURSIVE seq(n) AS (SELECT ? UNION ALL SELECT n+1 FROM seq WHERE n+1<?)
                    SELECT n, strftime('%Y-%m-%dT%H:%M:%fZ', '2020-01-01', '+'||(n*31)||' seconds') FROM seq
                    """,
                    (first, first + BATCH),
                )
                for insert in ROWS:
                    conn.execute(insert)
            first += BATCH
        print(
            f"Fixture: {path.stat().st_size / 10**9:.2f} GB, {first:,} messages, run events and audit events",
            flush=True,
        )
    # Start measuring after the fixture's dirty pages are on disk and ask Linux to evict those just written.
    with path.open("rb") as database:
        os.fsync(database.fileno())
        os.posix_fadvise(database.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)


def measure(path, size_mib):
    from backend import hubdb, migrations

    recorded = migrations.preflight(
        path, on_read=lambda c: {row[0] for row in c.execute("SELECT version FROM schema_migrations")}
    )
    if recorded is None:
        raise RuntimeError("The previous server did not create its schema")
    pending = [migration.version for migration in migrations.files() if migration.version not in recorded]
    if not pending:
        print("No pending migrations from the previous release.")
        return 0
    print(f"Pending migrations: {', '.join(pending)}", flush=True)
    populate(path, size_mib)
    timings = {}

    def finished(version, seconds):
        timings[version] = seconds
        print(f"Migration {version}: {seconds:.2f}s", flush=True)

    hubdb.connect(path, migration_finished=finished).close()
    if timings.keys() != set(pending):
        raise RuntimeError("The migration run did not time every pending file")
    total = sum(timings.values())
    slow = [version for version, elapsed in timings.items() if elapsed > BUDGET_SECONDS]
    print(f"Total migration time: {total:.2f}s (budget {BUDGET_SECONDS}s)", flush=True)
    if slow:
        print(f"Over {BUDGET_SECONDS}s: {', '.join(slow)}", flush=True)
    return int(total > BUDGET_SECONDS)


def run_images(previous, candidate, size_mib):
    name = "tico-migration-speed-" + uuid.uuid4().hex[:12]
    subprocess.run(["docker", "volume", "create", name], check=True, stdout=subprocess.DEVNULL, timeout=60)
    run = [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        "--network",
        "none",
        "--volume",
        f"{name}:/data",
        "--env",
        "SQLITE_TMPDIR=/data",
        "--entrypoint",
        "python",
    ]
    try:
        # Use the published image's own schema, including the version/checksum ledger.
        subprocess.run(
            [*run, previous, "-c", f"from backend import hubdb; hubdb.connect({str(FIXTURE)!r}).close()"],
            check=True,
            timeout=300,
        )
        return subprocess.run(
            [*run, candidate, "-m", "scripts.check_migration_speed", "measure", str(size_mib)],
            check=False,
            timeout=1800,
        ).returncode
    finally:
        subprocess.run(["docker", "rm", "-f", name], check=False, capture_output=True, timeout=60)
        subprocess.run(["docker", "volume", "rm", name], check=True, timeout=60)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    images = modes.add_parser("images")
    images.add_argument("previous")
    images.add_argument("candidate")
    images.add_argument("size_mib", type=int, nargs="?", default=FIXTURE_MIB)
    fixture = modes.add_parser("measure")
    fixture.add_argument("size_mib", type=int)
    args = parser.parse_args()
    if args.size_mib < 1:
        parser.error("size_mib must be positive")
    if args.mode == "images":
        return run_images(args.previous, args.candidate, args.size_mib)
    return measure(FIXTURE, args.size_mib)


if __name__ == "__main__":
    raise SystemExit(main())
