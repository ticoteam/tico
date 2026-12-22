"""Scratch: the per-connection statement cache: CPU per page, memory per connection, and what fills it."""

import collections
import ctypes
import json
import os
import re
import sqlite3
import sys

from backend import flight
from backend.flight import fingerprint
from backend.tests.helpers.api import headers, runner
from bench_overlap.bench_reads import ARM, Plain, client, measure  # noqa: F401
from bench_overlap.seeding import seed

H = None
SIZES = (128, 192, 256, 384, 512, 1024)


def more(api, tid):
    """Tasks whose rooms, steps and people differ in number, so lists of ids differ in length."""
    from backend.store import H

    out = []
    with api.app.state.store.transaction() as c:
        bots = [r[0] for r in c.execute('SELECT id FROM bots')]
        for k in range(48):
            who = ('human:ana', 'human:ben', 'human:cara')[k % 3]
            t = H.task_create(c, who, f'Plan {k}', f'About {k}', f'bot:{bots[k % len(bots)]}', lint=False)['id']
            for n in range(k % 17):
                H.task_comment(c, ('human:ana', 'human:ben')[n % 2], t, f'Note {n}', wake=False)
            for n in range(k % 6):
                H.task_create(c, 'human:ana', f'Step {n}', 'Do', 'human:ben', parent_id=t, lint=False)
            out.append(t)
    return out, bots


def pages(api):
    tid = seed(api)
    tasks, bots = more(api, tid)
    nine = [f'tasks/{tid}', f'tasks/{tid}?view=detail', 'tasks?limit=50', 'me', 'needs-you', 'inbox', 'bots', 'goals']
    nine += ['files?limit=50']
    wide = [f'tasks/{t}' + ('?view=detail' if k % 3 else '') for k, t in enumerate(tasks)]
    wide += [f'tasks?limit={n}' for n in (5, 12, 25, 33, 50, 80)] + ['tasks?q=plan', 'tasks?status=open&brief=1']
    wide += [f'bots/{b}' for b in bots[:4]] + nine
    wide += 'inbox/count config automations notes org docs threads threads/catch-up search?q=plan pipelines'.split()
    wide += 'credential-runtime repositories usage people members skills tools computers activity schedules'.split()
    ok = [p for p in wide if api.get('/api/v2/' + p, headers=headers('ana-test')).status_code == 200]
    print('ARM pages not answered', [p for p in wide if p not in ok], 'answered', len(ok), flush=True)
    step = 17
    while len(ok) % step == 0:
        step += 2
    return nine, [ok[i * step % len(ok)] for i in range(len(ok))]


def library():
    name = next(line.split()[-1] for line in open('/proc/self/maps') if 'libsqlite3' in line)
    lib = ctypes.CDLL(name)
    lib.sqlite3_next_stmt.restype = ctypes.c_void_p
    lib.sqlite3_next_stmt.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.sqlite3_stmt_status.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    lib.sqlite3_db_status.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    return lib


def held(lib, conn):
    """Statements a connection keeps, and the bytes SQLite says they use (SQLITE_DBSTATUS_STMT_USED)."""
    db = ctypes.c_void_p.from_address(id(conn) + object.__basicsize__).value
    n, at = 0, None
    while at := lib.sqlite3_next_stmt(db, at):
        n += 1
    now, high = ctypes.c_int(), ctypes.c_int()
    assert lib.sqlite3_db_status(db, 3, ctypes.byref(now), ctypes.byref(high), 0) == 0
    return n, now.value


def rss():
    with open('/proc/self/smaps_rollup') as f:
        return next(int(line.split()[1]) for line in f if line.startswith('Anonymous:'))


def lru(calls, size):
    """What a cache of `size` misses, connection by connection, first uses aside."""
    kept, seen, again = collections.defaultdict(collections.OrderedDict), set(), collections.Counter()
    for conn, sql in calls:
        mine = kept[conn]
        if sql in mine:
            mine.move_to_end(sql)
            continue
        if (conn, sql) in seen:
            again[sql] += 1
        seen.add((conn, sql))
        mine[sql] = 1
        if len(mine) > size:
            mine.popitem(last=False)
    return again


def study(api, name, get, paths):
    calls, args, sites = [], {}, {}
    inner = flight.TimedConnection.execute

    def execute(self, sql, parameters=()):
        calls.append((id(self), sql))
        args.setdefault(sql, parameters)
        if sql not in sites:
            f = sys._getframe(1)
            while f.f_code.co_filename.rsplit('/', 1)[-1] in ('read_cache.py', 'flight.py', 'store.py'):
                f = f.f_back
            sites[sql] = f'{f.f_code.co_filename.split("/work/")[-1]}:{f.f_lineno}'
        return inner(self, sql, parameters)

    for p in paths:
        get(p, 0)
    flight.TimedConnection.execute = execute
    for i in range(3):
        for p in paths:
            get(p, i)
    flight.TimedConnection.execute = inner
    texts = {s for _, s in calls}
    family = collections.defaultdict(set)
    for s in texts:
        family[fingerprint(s) + str(len(re.sub(r'[\s?,]|\d', '', s)))].add(s)
    varied = {s for g in family.values() if len(g) > 1 for s in g}
    print(
        'LRU',
        name,
        'statements',
        len(calls),
        'texts',
        len(texts),
        'shapes',
        len(family),
        'connections',
        len({c for c, _ in calls}),
        'texts that differ only in a list or number',
        len(varied),
        flush=True,
    )
    for size in SIZES:
        again = lru(calls, size)
        first = len(set(calls))
        lists = sum(n for s, n in again.items() if s in varied)
        fixed = lru([c for c in calls if c[1] not in varied], size)
        print(
            'LRU',
            name,
            'size',
            size,
            'first uses',
            first,
            'prepared again',
            sum(again.values()),
            'of them varied',
            lists,
            'fixed ones if no varied text existed',
            sum(fixed.values()),
            flush=True,
        )
        if size in (128, 256):
            where = collections.Counter()
            for s, n in again.items():
                where[('varied ' if s in varied else 'fixed ') + sites[s]] += n
            print('LRU', name, 'size', size, 'sites', where.most_common(14), flush=True)
    top = sorted((g for g in family.values() if len(g) > 1), key=len, reverse=True)[:12]
    print('LRU', name, 'most texts', [(len(g), sites[next(iter(g))]) for g in top], flush=True)
    return [(s, args[s]) for s in dict.fromkeys(s for _, s in calls)]


def test_stmts(client, capfd):  # noqa: F811
    api = client
    with capfd.disabled():
        store = api.app.state.store
        api.app.state.fair_share.budgets.clear()
        nine, wide = pages(api)
        bad = []

        def get(path, i):
            r = api.get('/api/v2/' + path, headers=headers(('ana-test', 'ben-test', 'cara-test')[i % 3]))
            if r.status_code not in (200, 403, 404):
                bad.append((path, r.status_code))

        what = os.environ['BENCH_WHAT']
        if what == 'study':
            study(api, 'nine', get, nine)
            found = study(api, 'wide', get, wide)
            lib = library()
            reads = [
                (s, a)
                for s, a in found
                if s.lstrip()[:6].upper() in ('SELECT', 'WITH A') or s.lstrip()[:4].upper() == 'WITH'
            ]
            for size in (0, 128, 192, 256, 384, 512):
                conns = [
                    sqlite3.connect(store.settings.db_path, cached_statements=size, factory=Plain, isolation_level=None)
                    for _ in range(25)
                ]
                for c in conns:
                    store._configure(c)
                failed = 0
                before = rss()
                for c in conns:
                    for s, a in reads:
                        try:
                            c.execute(s, a).fetchall()
                        except sqlite3.Error:
                            failed += 1
                after = rss()
                n, used = held(lib, conns[0])
                print(
                    'MEM',
                    json.dumps(
                        {
                            'cap': size,
                            'texts': len(reads),
                            'failed': failed // 25,
                            'kept': n,
                            'stmt_kb': round(used / 1024),
                            'rss_kb_each': round((after - before) / 25),
                        }
                    ),
                    flush=True,
                )
                for c in conns:
                    c.close()
        else:

            def cycle(paths):
                def one(k, i):
                    for j in range(len(paths)):
                        get(paths[(j + 5 * k) % len(paths)], i + j)

                return one

            for paths in (nine, wide):
                for i in range(3):
                    cycle(paths)(0, i)
            measure('nine', cycle(nine))
            measure(f'wide-{len(wide)}', cycle(wide))
            lib = library()
            got = [held(lib, c) for c in store.pool]
            print('MEM', ARM, 'pooled connections', [(n, round(b / 1024)) for n, b in got], flush=True)
        print('FAILED', len(bad), bad[:4], flush=True)


assert runner
