"""op:// values in a secrets file are read from 1Password before a turn; the token stays home."""

import subprocess
import unittest

from clients import op_refs


class OnePassword(unittest.TestCase):
    def fake_op(self, answers):
        def run(cmd, **kw):
            ref = cmd[-1]
            self.seen.append((cmd, kw.get("env", {}).get("OP_SERVICE_ACCOUNT_TOKEN")))
            if ref in answers:
                return subprocess.CompletedProcess(cmd, 0, answers[ref], "")
            return subprocess.CompletedProcess(cmd, 1, "", "[ERROR] 2026/09/06 could not find item")

        self.seen = []
        return run

    def test_references_resolve_and_the_token_is_stripped(self):
        env = {
            "OP_SERVICE_ACCOUNT_TOKEN": "ops_secret",
            "UPFLUENCE_EMAIL": "op://vault/Upfluence/username",
            "UPFLUENCE_PASSWORD": "op://vault/Upfluence/password",
            "PANGRAM_API_KEY": "plain",
        }
        out = op_refs.resolve_op_refs(
            env,
            run=self.fake_op(
                {"op://vault/Upfluence/username": "bots@acme.example", "op://vault/Upfluence/password": "hunter2"}
            ),
        )
        self.assertEqual(out, {"UPFLUENCE_EMAIL": "ok", "UPFLUENCE_PASSWORD": "ok"})
        self.assertEqual(env["UPFLUENCE_EMAIL"], "bots@acme.example")
        self.assertEqual(env["UPFLUENCE_PASSWORD"], "hunter2")
        self.assertEqual(env["PANGRAM_API_KEY"], "plain")
        self.assertTrue(all(tok == "ops_secret" for _, tok in self.seen))

    def test_no_references_ask_nothing(self):
        env = {"PLAIN": "value"}
        self.assertEqual(op_refs.resolve_op_refs(env, run=self.fake_op({})), {})
        self.assertEqual(self.seen, [])

    def test_without_the_token_every_reference_is_emptied_and_says_why(self):
        env = {"KEY": "op://vault/item/field"}
        out = op_refs.resolve_op_refs(env, run=self.fake_op({}))
        self.assertEqual(env["KEY"], "")
        self.assertIn("OP_SERVICE_ACCOUNT_TOKEN is not set", out["KEY"])
        self.assertEqual(self.seen, [])

    def test_a_reference_that_fails_is_emptied_with_ops_reason(self):
        def missing(cmd, **kw):
            raise FileNotFoundError(cmd[0])

        def slow(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, op_refs.OP_TIMEOUT_S)

        for run, reason in (
            (missing, "is not installed"),
            (slow, "timed out"),
            (self.fake_op({}), "could not find item"),
        ):
            env = {"OP_SERVICE_ACCOUNT_TOKEN": "ops_secret", "KEY": "op://vault/item/field"}
            self.seen = []
            out = op_refs.resolve_op_refs(env, run=run)
            self.assertEqual(env["KEY"], "")
            self.assertIn(reason, out["KEY"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
