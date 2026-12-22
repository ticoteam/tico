"""Scratch: CPU per read alone and with others at once. BENCH_* variables pick the arm; one line of JSON per result."""

import dataclasses
import functools
import gc
import json
import os
from pathlib import Path
import resource
import sqlite3
import statistics
import sys
import threading
import time

import pytest

from backend.tests.helpers.api import headers
from bench_overlap.seeding import seed

ARM = os.environ.get('BENCH_ARM', 'ft')
LEVELS = [int(n) for n in os.environ.get('BENCH_LEVELS', '1,2,4').split(',')]
SECS = float(os.environ.get('BENCH_SECS', '2'))
ROUNDS = int(os.environ.get('BENCH_ROUNDS', '3'))
WHAT = os.environ.get('BENCH_WHAT', 'read').split(',')
SYNC = os.environ.get('BENCH_SYNC')  # a folder: say ready, then start with the other processes
TOKENS = ['ana-test', 'ben-test', 'cara-test']


def usage():
    r = resource.getrusage(resource.RUSAGE_SELF)
    return r.ru_utime, r.ru_stime, r.ru_minflt, r.ru_nvcsw + r.ru_nivcsw


def drive(op, threads, secs):
    """Run op(k, i) on `threads` threads for `secs`: CPU ms, user ms, system ms, faults and switches per op."""
    done = [0] * threads
    end = [0.0]
    start = threading.Barrier(threads, action=lambda: end.__setitem__(0, time.perf_counter() + secs))

    def work(k):
        start.wait()
        i = 0
        stop = end[0]
        while time.perf_counter() < stop:
            op(k, i)
            i += 1
        done[k] = i

    ts = [threading.Thread(target=work, args=(k,)) for k in range(threads)]
    a, t0 = usage(), time.perf_counter()
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    b, wall = usage(), time.perf_counter() - t0
    n = sum(done)
    user, system = (b[0] - a[0]) * 1e3 / n, (b[1] - a[1]) * 1e3 / n
    return {
        'cpu': user + system,
        'user': user,
        'sys': system,
        'faults': (b[2] - a[2]) / n,
        'switches': (b[3] - a[3]) / n,
        'rate': n / wall,
    }


def measure(name, op, levels=None):
    levels = levels or LEVELS
    got = {n: [] for n in levels}
    gcs = {n: 0 for n in levels}
    for _ in range(ROUNDS):
        for n in levels:
            g0 = sum(s['collections'] for s in gc.get_stats())
            got[n].append(drive(op, n, SECS))
            gcs[n] += sum(s['collections'] for s in gc.get_stats()) - g0
    base = statistics.median(r['cpu'] for r in got[levels[0]])
    for n, rs in got.items():
        m = {k: round(statistics.median(r[k] for r in rs), 4) for k in rs[0]}
        cpus = [r['cpu'] for r in rs]
        line = {'arm': ARM, 'what': name, 'n': n, 'ratio': round(m['cpu'] / base, 3), **m}
        line.update(lo=round(min(cpus), 4), hi=round(max(cpus), 4), gcs=gcs[n])
        print('RESULT ' + json.dumps(line), flush=True)


def spin(k, i):
    x = 0
    for j in range(20000):
        x += j & 7
    return x


class Plain(sqlite3.Connection):
    """No timing, no pool."""


class Shared:
    """One object every thread reads an attribute of: its reference count is what they share."""

    def __init__(self):
        self.box = [1, 2, 3]
        self.lock = threading.Lock()


@pytest.fixture
def client(tmp_path, api_database, monkeypatch):
    """The api fixture's app, with the flight recorder on as a server has it (BENCH_RECORDER=0 leaves it off)."""
    from backend.tests.helpers import api_app

    plain = api_app.api_settings
    on = os.environ.get('BENCH_RECORDER') != '0'
    monkeypatch.setattr(api_app, 'api_settings', lambda path: dataclasses.replace(plain(path), flight_recorder=on))
    if os.environ.get('BENCH_STMTS'):
        connect = functools.partial(sqlite3.connect, cached_statements=int(os.environ['BENCH_STMTS']))
        monkeypatch.setattr(sqlite3, 'connect', connect)
    yield from api_app.api_client(tmp_path, api_database)


def test_bench(client, capfd):
    api = client
    with capfd.disabled():
        store = api.app.state.store
        api.app.state.fair_share.budgets.clear()
        tid = seed(api)
        url = {
            'read': f'/api/v2/tasks/{tid}',
            'detail': f'/api/v2/tasks/{tid}?view=detail',
            'list': '/api/v2/tasks?limit=50',
            'me': '/api/v2/me',
            'needs': '/api/v2/needs-you',
        }
        bad = []

        def get(path):
            def one(k, i):
                r = api.get(path, headers=headers(TOKENS[(k + i) % 3]))
                if r.status_code != 200:
                    bad.append(f'{path} {r.status_code} {r.text[:120]}')

            return one

        gil = getattr(sys, '_is_gil_enabled', lambda: True)()
        print(
            'ARM',
            ARM,
            'python',
            sys.version.split()[0],
            'gil',
            gil,
            'sqlite',
            sqlite3.sqlite_version,
            'cpus',
            os.process_cpu_count(),
            flush=True,
        )
        calls = []
        if 'sql' in WHAT:
            with store.read() as c:
                cls = next(k for k in type(c).__mro__ if k.__name__ == 'TimedConnection')
            inner = cls.execute

            def recorded(self, sql, parameters=()):
                calls.append((sql, parameters if isinstance(parameters, dict) else tuple(parameters)))
                return inner(self, sql, parameters)

            warm = get(url['read'])
            for i in range(6):
                warm(0, i)
            cls.execute = recorded
            warm(0, 0)
            cls.execute = inner
        for name in url:
            if name in WHAT:
                for i in range(20):
                    get(url[name])(0, i)
        gc.collect()
        gc.freeze()
        if os.environ.get('BENCH_GC') == 'off':
            gc.disable()
        if SYNC:
            print('READY', flush=True)
            while not Path(SYNC, 'go').exists():
                time.sleep(0.01)
        if 'spin' in WHAT:
            measure('spin', spin)
        if 'shared' in WHAT:
            box = Shared()

            def refs(k, i):
                for _ in range(5000):
                    _ = box.box

            def locks(k, i):
                for _ in range(5000):
                    with box.lock:
                        pass

            measure('refs-on-one-object', refs)
            measure('one-lock', locks)
        if 'sql' in WHAT:
            plain = []
            tried = store.connect(factory=Plain, check_same_thread=False)
            for sql, args in calls:
                if sql.lstrip()[:6].upper() not in (
                    'SELECT',
                    'WITH V',
                    'WITH R',
                ) and not sql.lstrip().upper().startswith('WITH'):
                    continue
                try:
                    tried.execute(sql, args).fetchall()
                    plain.append((sql, args))
                except sqlite3.Error:
                    pass
            tried.close()
            print(
                'ARM',
                ARM,
                'statements in a read',
                len(calls),
                'replayed',
                len(plain),
                'distinct',
                len({s for s, _ in plain}),
                flush=True,
            )
            own = [store.connect(factory=Plain, check_same_thread=False) for _ in range(max(LEVELS))]
            timed = [store.connect(check_same_thread=False) for _ in range(max(LEVELS))]

            def replay(conns):
                def one(k, i):
                    c = conns[k]
                    for sql, args in plain:
                        c.execute(sql, args).fetchall()

                return one

            def prepare(k, i):
                c = own[k]
                for sql, args in plain:
                    c.execute(sql + ' ' * (1 + i % 300), args)

            measure('sql', replay(own))
            measure('sql-with-recorder', replay(timed))
            measure('sql-prepared-each-time', prepare)
            for c in own + timed:
                c.close()
        if 'imports' in WHAT:
            from backend.hubdb_reads import _H

            def one(k, i):
                for _ in range(1000):
                    _H()

            measure('1000-hub-lookups', one)
        for name in url:
            if name in WHAT:
                measure(name, get(url[name]))
        if 'mixed' in WHAT:
            paths = [*url.values(), '/api/v2/inbox', '/api/v2/bots', '/api/v2/goals', '/api/v2/files?limit=50']
            ops = [get(path) for path in paths]

            def mixed(k, i):
                for j in range(len(ops)):
                    ops[(j + 2 * k) % len(ops)](k, i)

            for i in range(5):
                mixed(0, i)
            measure('nine-pages', mixed)
        if os.environ.get('BENCH_PROFILE'):
            folder = Path(os.environ['BENCH_PROFILE'])
            for n in (1, 4):
                (folder / f'{ARM}-{n}').write_text(str(os.getpid()))
                drive(get(url['read']), n, float(os.environ.get('BENCH_PROFILE_SECS', '14')))
                (folder / f'{ARM}-{n}-done').touch()
                time.sleep(1.5)
        print('FAILED', len(bad), bad[:2], flush=True)
