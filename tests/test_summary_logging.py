"""A held or blocked apply's reason reaches the job log as well as the step summary."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
REASON = "Automatic apply held for manual approval. The fixture reason."

# Each script that writes a hold or block reason to the summary, and the Python program whose output it carries.
SCRIPTS = {
    "approve-merge.sh": "merge_approval.py",
    "generate-stack-plan.sh": "post_merge_plan.py",
    "verify-stack.sh": "post_merge_plan.py",
}


class SummaryLoggingTest(unittest.TestCase):
    def run_script(self, script, program, status=0):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        repository = Path(directory.name)
        (repository / ".github/ci").mkdir(parents=True)
        (repository / "scripts").mkdir()
        shutil.copy(ROOT / ".github/ci" / script, repository / ".github/ci" / script)
        (repository / ".github/ci" / program).write_text(
            f"import sys\nprint({REASON!r})\nsys.exit({status})\n"
        )
        stub = repository / "scripts/run-private-tofu-plan.sh"
        stub.write_text("#!/usr/bin/env bash\n")
        stub.chmod(0o755)
        summary = repository / "summary.md"
        result = subprocess.run(
            ["bash", f".github/ci/{script}", "provenance.json"], cwd=repository, capture_output=True, text=True,
            env={**os.environ, "GITHUB_STEP_SUMMARY": str(summary), "RUNNER_TEMP": directory.name,
                 "STACK_ROOT": "stacks/fixture"},
        )
        return result, summary.read_text() if summary.exists() else ""

    def test_the_reason_is_in_the_job_log_and_the_summary(self):
        for script, program in SCRIPTS.items():
            with self.subTest(script):
                result, summary = self.run_script(script, program)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(REASON, result.stdout)
                self.assertIn(REASON, summary)

    def test_a_failing_program_still_fails_the_step(self):
        for script, program in SCRIPTS.items():
            with self.subTest(script):
                result, summary = self.run_script(script, program, status=1)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(REASON, result.stdout)
                self.assertIn(REASON, summary)


if __name__ == "__main__":
    unittest.main()
