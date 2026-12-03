#!/usr/bin/env python3
"""Growth's two time budgets, timed on this computer with fictional data.

- AC-2: the channel read (GET growth/channels/seo) at 24 months, 20 channels and 200 tasks, under 1 s.
- AC-18: compute over 100,000 customers across 36 months, in every cut and grain, under 60 s.

The tests count the work these do, which a loaded computer does not change (test_growth_brief AC-2,
test_growth_computed AC-18); this times the same work on the same data (backend/tests/helpers/growth_sizes.py). It
prints one line per budget with each round's seconds, and exits 1 when the median round misses a budget. Run it on a
quiet computer, before and after a change to the Growth read or compute:

    .venv/bin/python scripts/benchmark_growth.py [--rounds 3]
"""

import argparse
from pathlib import Path
import statistics
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import conftest  # noqa: F401  isolates registry and AWS credentials just as the tests do
from backend.modules.growth import growth_computed as GX
from backend.tests.helpers import growth_sizes as S
from backend.tests.helpers.api import get
from backend.tests.helpers.api_app import api_client
from backend.tests.helpers.growth_computed import TODAY


def channel_read(rounds):
    """Seconds for each of `rounds` channel reads at AC-2's size, each after one warm read."""
    with tempfile.TemporaryDirectory() as root:
        client = api_client(Path(root))
        api = next(client)
        try:
            S.ac2_one_of_each(api)
            S.ac2_grow(api)
            get(api, "growth/channels/seo")
            seconds = []
            for _ in range(rounds):
                begun = time.perf_counter()
                out = get(api, "growth/channels/seo")
                seconds.append(time.perf_counter() - begun)
            assert len(out["months"]) == 6, out["months"]
            return seconds
        finally:
            client.close()


def compute_every_cut(rounds):
    """Seconds for each of `rounds` computes of 100,000 customers, every cut and grain in one round."""
    facts = S.ac18_facts(100_000)
    seconds = []
    for _ in range(rounds):
        begun = time.perf_counter()
        for cut in GX.CUTS:
            for grain in GX.GRAINS:
                GX.compute(facts, TODAY, cut=cut, grain=grain, channels=S.AC18_CHANNELS)
        seconds.append(time.perf_counter() - begun)
    return seconds


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args(argv)
    missed = False
    for name, budget, seconds in (
        ("AC-2 channel read", S.AC2_SECONDS, channel_read(args.rounds)),
        ("AC-18 compute", S.AC18_SECONDS, compute_every_cut(args.rounds)),
    ):
        median = statistics.median(seconds)
        verdict = "ok" if median < budget else "OVER"
        missed = missed or verdict == "OVER"
        rounds = ", ".join(f"{s:.3f}" for s in seconds)
        print(f"{name}: median {median:.3f} s of {budget:g} s budget, {verdict} (rounds: {rounds})")
    return 1 if missed else 0


if __name__ == "__main__":
    sys.exit(main())
