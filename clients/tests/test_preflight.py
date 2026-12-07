"""Preflight (clients/preflight.py) over a repo built in a temp folder: no git remote, no model, no mail."""

import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clients import preflight as PF


def lines(fn, *args):
    r = PF.Report("t")
    with contextlib.redirect_stdout(io.StringIO()) as out:
        result = fn(r, *args)
    return r, out.getvalue().splitlines(), result


class Manifest(unittest.TestCase):
    def test_a_manifest_that_names_another_employee_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "employee.yaml").write_text("name: someone-else\n")
            r, out, m = lines(PF.check_manifest, "seo", d)
        self.assertEqual(m, {"name": "someone-else"})
        self.assertEqual(r.counts["FAIL"], 1)
        self.assertTrue(any("expected 'seo'" in l for l in out))


class Runtime(unittest.TestCase):
    def test_a_bot_with_no_limit_of_its_own_shows_the_day_default(self):
        r, out, _ = lines(PF.check_runtime, {"name": "seo", "runtime": "no-such-runtime"}, {})
        self.assertIn("max_run_minutes=1440", out[0])


class RetiredMailCli(unittest.TestCase):
    """`mail.sh` is gone: a bot told to run it fails every mail step."""

    PATTERN = next(pattern for pattern, why in PF.STALE if "mail.sh" in why)

    def test_no_template_or_policy_tells_a_bot_to_run_it(self):
        root = Path(__file__).resolve().parents[2]
        hits = [
            f"{path.relative_to(root)}:{n}"
            for base in ("templates", "policies")
            for path in sorted((root / base).rglob("*"))
            if path.is_file() and path.suffix in (".md", ".yaml", ".yml", ".json", ".txt")
            for n, line in enumerate(path.read_text(errors="replace").splitlines(), 1)
            if self.PATTERN.search(line)
        ]
        self.assertEqual(hits, [])

    def test_a_bot_repo_that_still_names_it_is_warned(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "AGENTS.md").write_text("Read the inbox: `$HUB_DIR/scripts/mail.sh inbox --untriaged`.\n")
            r, out, _ = lines(PF.check_stale, d)
        self.assertEqual(r.counts["WARN"], 1)
        self.assertIn("tico email", out[0])


class RepoAndModels(unittest.TestCase):
    def test_check_repo_reports_clean_tree_and_missing_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / ".git").mkdir()
            calls = []

            def fake_run(argv, **kw):
                calls.append((argv, kw.get("check")))
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

            with mock.patch.object(PF.subprocess, "run", side_effect=fake_run):
                r, out, ok = lines(PF.check_repo, d)
        self.assertTrue(ok)
        self.assertEqual([c[1] for c in calls], [False, False])
        self.assertEqual(r.counts["FAIL"], 1)
        self.assertTrue(any("no git remote" in line for line in out))

    def test_listed_models_parses_cli_output(self):
        out = PF.listed_models([sys.executable, "-c", "print('  * acme-2 (default)\\n  - acme-1')"])
        self.assertEqual(out, {"acme-2", "acme-1"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
