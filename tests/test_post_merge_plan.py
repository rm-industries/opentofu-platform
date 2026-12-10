"""post_merge_plan.py's command line: each mode classifies the plan, and only a saved plan writes an artifact."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from registry_fixture import REGISTRY, ROOT, WEBSITE_ENTRY, WEBSITE_STACK, registered_stacks
from test_website_hosting_plan import creation_plan


SCRIPT = ROOT / ".github/ci/post_merge_plan.py"


class PostMergePlanCommandTest(unittest.TestCase):
    def setUp(self):
        registered_stacks(self, {**REGISTRY, WEBSITE_STACK: WEBSITE_ENTRY})
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.private = self.folder / "private"
        self.private.mkdir()
        (self.private / "plan.json").write_text(json.dumps(creation_plan()))
        (self.private / "plan.tfplan").write_text('{"encryption_version":"v0","encrypted_data":"fixture"}')

    def run_mode(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args], capture_output=True, text=True,
            env={
                **os.environ, "STACK_ID": WEBSITE_STACK, "GITHUB_OUTPUT": str(self.folder / "output"),
                "GITHUB_REPOSITORY": "test/repo", "GITHUB_SHA": "a" * 40, "GITHUB_RUN_ID": "2",
                "GITHUB_RUN_ATTEMPT": "1", "TF_VAR_shared_state_passphrase": "fixture-passphrase",
                "STATE_IDENTITY": WEBSITE_ENTRY["state_identity"],
            },
        )

    def test_a_saved_plan_writes_the_artifact_and_the_policy(self):
        result = self.run_mode("save", str(self.private), str(self.folder / "artifact"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"### OpenTofu saved plan for `{WEBSITE_STACK}`", result.stdout)
        self.assertEqual(json.loads((self.folder / "artifact/provenance.json").read_text())["policy"], "routine")
        self.assertEqual((self.folder / "output").read_text(), "policy=routine\n")

    def test_a_saved_plan_needs_an_artifact_directory(self):
        result = self.run_mode("save", str(self.private))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.folder / "output").exists())

    def test_a_local_plan_needs_no_artifact_directory_and_writes_nothing(self):
        result = self.run_mode("local", str(self.private))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"### OpenTofu local plan for `{WEBSITE_STACK}`", result.stdout)
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()), ["private"])

    def test_a_local_plan_refuses_an_artifact_directory(self):
        result = self.run_mode("local", str(self.private), str(self.folder / "artifact"))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.folder / "artifact").exists())

    def test_verification_fails_on_differences_and_writes_nothing(self):
        result = self.run_mode("verify", str(self.private))
        self.assertIn("Fresh read-only verification found differences.", result.stderr)
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()), ["private"])

    def test_an_unknown_mode_fails(self):
        result = self.run_mode("saved plan", str(self.private), str(self.folder / "artifact"))
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.folder / "artifact").exists())


if __name__ == "__main__":
    unittest.main()
