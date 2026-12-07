#!/usr/bin/env python3
"""Time `GET runner-model-credentials` (model_subscriptions.keys_for), the claim's subscriptions
(model_subscriptions.for_claim) and the Computers page's keys (key_listing) on a seeded hub, and print each query's plan.

    python3 scripts/benchmark_model_keys.py [--repo CHECKOUT] [--computers 50] [--subscriptions 200] [--bots 200]

`--repo` is the checkout whose `backend` is measured (this one by default). The data are fictional: each computer's own
Claude key (a subscription that points at its vault credential, given to that computer), one Claude key given to the
rest, Settings > Models plans given for Codex, and a key or a token for each bot: a Claude key is its Paid by pick, a
GitHub token a grant.
"""

import argparse
import json
from pathlib import Path
from sqlite3 import Connection
import statistics
import sys
import tempfile
import time
from typing import cast
import uuid

NOW = "2026-11-17T00:00:00.000000Z"


def insert(c, table, values):
    """A row in `table` with `values`, its other required columns filled."""
    row = dict(values)
    for _, name, kind, notnull, default, pk in c.execute(f"PRAGMA table_info({table})"):
        if name not in row and notnull and default is None and not pk:
            row[name] = 0 if "INT" in (kind or "").upper() else f"{name}-{uuid.uuid4().hex[:12]}"
    c.execute(f"INSERT INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))


def seed(c, vault, computers, subscriptions, bots):
    insert(c, "humans", {"id": "ana", "name": "Ana", "email": "ana@example.test"})

    def credential(env, name, source=""):
        cid = uuid.uuid4().hex
        ciphertext, nonce = vault.cipher.encrypt(c, cid, "sk-" + uuid.uuid4().hex)
        insert(
            c,
            "credentials",
            {
                "id": cid,
                "name": name,
                "kind": "api_key",
                "env": env,
                "preview": "sk-…abcd",
                "ciphertext": ciphertext,
                "nonce": nonce,
                "source": source,
                "created_at": NOW,
                "updated_at": NOW,
                "updated_by": "human:ana",
                "created_by": "human:ana",
            },
        )
        return cid

    def subscription(sid, name, kind, cid=None, owner=""):
        insert(
            c,
            "model_subscriptions",
            {
                "id": sid,
                "name": name,
                "kind": kind,
                "sealed": "" if cid else "x",
                "added_by": "human:ana",
                "owner_id": owner,
                "created_at": NOW,
                "updated_at": NOW,
                "credential_at": NOW if cid else None,
                "credential_id": cid,
            },
        )
        return sid

    def give(rid, runtime, sid):
        insert(
            c,
            "computer_subscriptions",
            {"runner_id": rid, "runtime": runtime, "subscription_id": sid, "set_by": "human:ana", "updated_at": NOW},
        )

    shared = subscription(uuid.uuid4().hex, "Team key", "anthropic_key", credential("ANTHROPIC_API_KEY", "Team key"))
    runners = []
    for i in range(computers):
        rid = f"r{i:03d}"
        runners.append(rid)
        own = i < computers * 4 // 5  # the rest run on the shared key
        key = {"name": "ANTHROPIC_API_KEY", "source": "computer" if own else "shared"}
        readiness = {
            "schema_version": 1,
            "runtimes": {
                "claude": {"installed": True, "authenticated": "ready", "key": key},
                "codex": {"installed": True, "authenticated": "ready"},
            },
            "bots": {},
        }
        insert(
            c,
            "runners",
            {"id": rid, "label": f"Box {i:03d}", "owner_id": "ana", "token_hash": uuid.uuid4().hex, "created_at": NOW},
        )
        c.execute("INSERT OR IGNORE INTO runner_states(runner_id) VALUES(?)", (rid,))  # a trigger may have made it
        c.execute(
            "UPDATE runner_states SET last_seen_at=?, readiness=?, capabilities=? WHERE runner_id=?",
            (NOW, json.dumps(readiness), json.dumps(["model_sign_out_v1", "model_keys_v1"]), rid),
        )
        if own:
            cid = credential("ANTHROPIC_API_KEY", f"ANTHROPIC_API_KEY for {rid}", "computer:" + rid)
            give(rid, "claude", subscription(uuid.uuid4().hex, f"Anthropic API · Box {i:03d}", "anthropic_key", cid))
        else:
            give(rid, "claude", shared)
    plans = [subscription(f"s{i:03d}", f"Plan {i:03d}", "codex_login", owner="human:ana") for i in range(subscriptions)]
    for i, rid in enumerate(runners):
        give(rid, "codex", plans[i % len(plans)])
    names = []
    for i in range(bots):
        bot = f"bot-{i:03d}"
        names.append(bot)
        insert(
            c, "bots", {"id": bot, "slug": bot, "display_name": f"Bot {i:03d}", "state": "active", "created_at": NOW}
        )
        if i % 2:
            cid = credential("ANTHROPIC_API_KEY", f"Key of {bot}")
            subscription(uuid.uuid4().hex[:32], f"Key of {bot}", "anthropic_key", cid, owner="human:ana")
        else:
            insert(
                c,
                "credential_grants",
                {
                    "id": uuid.uuid4().hex,
                    "credential_id": credential("GITHUB_TOKEN", f"Token of {bot}"),
                    "subject": "bot:" + bot,
                    "granted_by": "human:ana",
                    "created_at": NOW,
                },
            )
    return runners, names


def seed_agent_payers(c, runners, bots):
    """Each bot owned by Ana on a computer, paid for Codex by its computer's plan and, where it has a Claude key of its
    own, for Claude by that key."""
    c.executemany("INSERT INTO bot_config(bot,owner_id) VALUES(?,'ana')", [(bot,) for bot in bots])
    c.executemany(
        "INSERT INTO assignments VALUES(?,?,1,?,'human:ana')",
        [(bot, runners[i % len(runners)], NOW) for i, bot in enumerate(bots)],
    )
    picks = []
    for i, bot in enumerate(bots):
        plan = c.execute(
            "SELECT subscription_id FROM computer_subscriptions WHERE runner_id=? AND runtime='codex'",
            (runners[i % len(runners)],),
        ).fetchone()[0]
        picks.append((bot, "codex", "plan", plan))
        key = c.execute(
            "SELECT s.id FROM model_subscriptions s JOIN credentials v ON v.id=s.credential_id WHERE v.name=?",
            (f"Key of {bot}",),
        ).fetchone()
        if key:
            picks.append((bot, "claude", "key", key[0]))
    c.executemany(
        "INSERT INTO agent_subscriptions(bot,runtime,kind,subscription_id,set_by,updated_at) "
        "VALUES(?,?,?,?,'human:ana',?)",
        [(*pick, NOW) for pick in picks],
    )


def percentile(values, p):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(p / 100 * (len(ordered) - 1)))]


def timed(store, rounds, call):
    out = []
    for i in range(rounds):
        start = time.perf_counter()
        with store.read_transaction() as c:
            call(c, i)
        out.append((time.perf_counter() - start) * 1000)
    return {
        "p50_ms": round(percentile(out, 50), 3),
        "p95_ms": round(percentile(out, 95), 3),
        "mean_ms": round(statistics.fmean(out), 3),
    }


def plans(path, call):
    """{sql: [plan lines]} of every query `call` runs on a plain connection."""
    import sqlite3

    c = sqlite3.connect(path)
    c.row_factory = sqlite3.Row
    seen = []
    c.set_trace_callback(seen.append)
    try:
        call(c)
    finally:
        c.set_trace_callback(None)
    out = {}
    for sql in dict.fromkeys(s.strip() for s in seen):
        if not sql.upper().startswith(("SELECT", "WITH")):
            continue
        params = ("x",) * sql.count("?")
        out[" ".join(sql.split())] = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, params)]
    c.close()
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--computers", type=int, default=50)
    parser.add_argument("--subscriptions", type=int, default=200)
    parser.add_argument("--bots", type=int, default=200)
    parser.add_argument("--rounds", type=int, default=1000)
    args = parser.parse_args()
    sys.path.insert(0, str(args.repo.resolve()))
    from backend import model_subscriptions
    from backend.config import Settings
    from backend.credentials import Vault
    from backend.store import Store

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "hub.sqlite"
        store = Store(Settings(db_path=path))
        store.initialize(seed_market=False)
        vault = Vault(store)
        with store.transaction() as connection:
            c = cast(Connection, connection)
            runners, bots = seed(c, vault, args.computers, args.subscriptions, args.bots)
            seed_agent_payers(c, runners, bots)
            c.execute("ANALYZE")
            counts = {
                t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                for t in (
                    "runners",
                    "model_subscriptions",
                    "computer_subscriptions",
                    "agent_subscriptions",
                    "credentials",
                    "credential_grants",
                    "bots",
                )
            }

        def keys(c, i):
            reply, _ = model_subscriptions.keys_for(c, vault, runners[i % len(runners)], "claude")
            assert reply["credentials"], reply

        def listing(c, _):
            model_subscriptions.key_listing(c)

        def claim(c, i):
            runner = {"id": runners[i % len(runners)], "capabilities": '["attempt_credentials_v1"]'}
            model_subscriptions.for_claim(c, runner, {"runtime": ("claude", "codex")[i % 2]}, bot=bots[i % len(bots)])

        report = {
            "repo": str(args.repo),
            "rows": counts,
            "keys_for": timed(store, args.rounds, keys),
            "for_claim": timed(store, args.rounds, claim),
            "key_listing": timed(store, args.rounds, listing),
            "plans": {
                "keys_for": plans(path, lambda c: model_subscriptions.keys_for(c, vault, runners[0], "claude")),
                "for_claim": plans(path, lambda c: (claim(c, 0), claim(c, 1))),
                "key_listing": plans(path, model_subscriptions.key_listing),
            },
        }
    print(json.dumps(report, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
