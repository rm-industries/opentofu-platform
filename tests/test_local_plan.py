"""scripts/local-plan.sh, run against a copy of the sample client with a fake `op` and `tofu`."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

from test_website_hosting_plan import ACCOUNT, ACCOUNT_SECRET, ZONE, creation_plan


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/local-plan.sh"
FAKES = Path(__file__).resolve().parent / "fakes"
STACK = "example-website"
STACK_ROOT = "stacks/website/example.com"
ENVIRONMENT = "fixture-plan-environment"
# Every value the fake 1Password Environment loads. None may ever be printed.
SECRETS = ("fixture-state-key", "fixture-state-secret", "fixture-state-passphrase", "fixture-cloudflare-token",
           "Zml4dHVyZQ==", ACCOUNT_SECRET)


class LocalPlanTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name).resolve()
        self.client = self.folder / "client"
        shutil.copytree(ROOT / "examples/client", self.client)
        (self.folder / "plans.json").write_text(json.dumps({STACK_ROOT: creation_plan()}))
        self.temp = self.folder / "tmp"
        self.temp.mkdir()

    def run_plan(self, *args, **overrides):
        env = {
            "PATH": f"{FAKES}{os.pathsep}{os.environ['PATH']}", "HOME": str(self.folder), "LANG": "C.UTF-8",
            "TMPDIR": str(self.temp), "OPENTOFU_CLIENT_ROOT": str(self.client),
            "FAKE_LOGS": str(self.folder), "FAKE_TOFU_PLANS": str(self.folder / "plans.json"),
            # The signed-in desktop app, not a service-account token, authorizes a local `op`.
            "FAKE_OP_SESSION": "unlocked",
            # The plan GitHub environment's variables, which the operator exports.
            "R2_STATE_ENDPOINT": "https://fixture-account.r2.cloudflarestorage.com",
            "TF_VAR_cloudflare_account_id": ACCOUNT, "TF_VAR_cloudflare_zone_id": ZONE,
            **overrides,
        }
        started = time.monotonic()
        result = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)
        result.elapsed = time.monotonic() - started
        return result

    def log(self, name):
        path = self.folder / f"{name}.log"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_a_signed_in_plan_prints_only_the_sanitized_result(self):
        result = self.run_plan(STACK, ENVIRONMENT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"### OpenTofu local plan for `{STACK}`", result.stdout)
        self.assertIn("**Create** <code>&quot;cloudflare&#95;ruleset.redirects&quot;</code>", result.stdout)
        for secret in SECRETS:
            self.assertNotIn(secret, result.stdout + result.stderr)
        self.assertEqual([entry["environment"] for entry in self.log("op")], [ENVIRONMENT])
        planned = {Path(entry["stack"]) for entry in self.log("tofu")}
        self.assertEqual(planned, {self.client / STACK_ROOT})
        # The private plan, its JSON and the OpenTofu log are removed.
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_a_locked_1password_that_never_answers_times_out_with_a_clear_message(self):
        result = self.run_plan(STACK, ENVIRONMENT, FAKE_OP_SESSION="locked", LOCAL_PLAN_OP_TIMEOUT="2")
        self.assertNotEqual(result.returncode, 0)
        self.assertLess(result.elapsed, 15)
        self.assertIn("1Password is locked or not signed in", result.stderr)
        self.assertEqual((result.stdout, self.log("tofu")), ("", []))
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_a_signed_out_1password_fails_at_once_with_the_same_message(self):
        result = self.run_plan(STACK, ENVIRONMENT, FAKE_OP_SESSION="signed-out")
        self.assertNotEqual(result.returncode, 0)
        self.assertLess(result.elapsed, 15)
        self.assertIn("1Password is locked or not signed in", result.stderr)
        self.assertEqual(self.log("tofu"), [])

    def test_a_missing_environment_id_fails_before_calling_1password(self):
        result = self.run_plan(STACK)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Missing the plan 1Password Environment ID", result.stderr)
        self.assertIn("OP_ENVIRONMENT_ID", result.stderr)
        self.assertEqual(self.log("op"), [])

    def test_the_environment_id_can_come_from_op_environment_id(self):
        result = self.run_plan(STACK, OP_ENVIRONMENT_ID=ENVIRONMENT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([entry["environment"] for entry in self.log("op")], [ENVIRONMENT])

    def test_an_unregistered_stack_fails_before_calling_1password(self):
        result = self.run_plan("not-a-stack", ENVIRONMENT)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unknown OpenTofu stack.", result.stderr)
        self.assertEqual(self.log("op"), [])

    def test_a_failed_plan_prints_no_secret_and_cleans_up(self):
        (self.folder / "plans.json").write_text("{}")
        result = self.run_plan(STACK, ENVIRONMENT)
        self.assertNotEqual(result.returncode, 0)
        for secret in SECRETS:
            self.assertNotIn(secret, result.stdout + result.stderr)
        self.assertEqual(list(self.temp.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
