"""Check the trusted OpenTofu workflows' guardrails. Workflows can't run locally, so this reads them."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
TRUSTED = ("opentofu-plan.yml", "opentofu-plan-stack.yml", "opentofu-apply.yml",
           "opentofu-apply-stack.yml", "opentofu-adoption.yml")


def jobs(name):
    text = (WORKFLOWS / name).read_text()
    body = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([a-z][a-z0-9_-]*):\n", body, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2]))


def setting(job, key):
    match = re.search(rf"^    {key}: (.+)$", job, flags=re.MULTILINE)
    return match and match[1]


class TrustedWorkflowTest(unittest.TestCase):
    def test_push_to_main_skips_planning_when_no_stacks_are_registered(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory, "output")
            result = subprocess.run([sys.executable, ROOT / ".github/ci/stacks.py", ""], cwd=ROOT,
                                    env={**os.environ, "GITHUB_OUTPUT": str(output)}, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        plan = jobs("opentofu-plan.yml")
        self.assertIn("count: ${{ steps.stacks.outputs.count }}", plan["select"])
        if json.loads((ROOT / "opentofu-stacks.json").read_text()) == {}:
            self.assertEqual(outputs["count"], "0")
        # GitHub rejects an empty matrix, so the matrix job must be skipped rather than expanded.
        self.assertEqual(setting(plan["stack"], "if"), "needs.select.outputs.count != '0'")
        self.assertIn("fromJSON(needs.select.outputs.matrix)", plan["stack"])

    def test_trusted_jobs_run_only_from_main(self):
        for name in TRUSTED:
            for job_name, job in jobs(name).items():
                with self.subTest(workflow=name, job=job_name):
                    condition = setting(job, "if") or ""
                    needs = setting(job, "needs")
                    self.assertTrue(
                        condition.startswith("github.ref == 'refs/heads/main'") or needs,
                        "A trusted job must check main or depend on a job that does.",
                    )
        for name in ("opentofu-plan.yml", "opentofu-apply.yml", "opentofu-adoption.yml"):
            with self.subTest(workflow=name):
                self.assertEqual(setting(jobs(name)["select"], "if"), "github.ref == 'refs/heads/main'")

    def test_credentials_come_only_from_the_plan_and_apply_environments(self):
        profiles = json.loads((ROOT / ".github/ci/credential-profiles.json").read_text())
        self.assertEqual({(p["plan_environment"], p["apply_environment"]) for p in profiles.values()},
                         {("tofu-plan", "tofu-apply")})
        environments = set()
        for name in TRUSTED:
            for job in jobs(name).values():
                if setting(job, "environment"):
                    environments.add(setting(job, "environment"))
        self.assertEqual(environments, {
            "${{ inputs.plan_environment }}", "${{ inputs.apply_environment }}",
            "${{ needs.select.outputs.plan_environment }}",
        })
        apply = jobs("opentofu-apply-stack.yml")
        self.assertEqual(setting(apply["apply"], "environment"), "${{ inputs.apply_environment }}")
        self.assertEqual(setting(apply["verify"], "environment"), "${{ inputs.plan_environment }}")

    def test_state_writers_share_a_state_concurrency_group_without_cancellation(self):
        groups = {}
        for name in ("opentofu-plan.yml", "opentofu-apply.yml", "opentofu-adoption.yml"):
            for job_name, job in jobs(name).items():
                if "concurrency:" in job:
                    block = job.split("concurrency:\n", 1)[1]
                    groups[(name, job_name)] = re.findall(r"^      (group|cancel-in-progress): (.+)$", block,
                                                          flags=re.MULTILINE)[:2]
        self.assertEqual(groups, {
            ("opentofu-plan.yml", "stack"): [("group", "${{ matrix.state_group }}"), ("cancel-in-progress", "false")],
            ("opentofu-apply.yml", "apply"): [("group", "${{ needs.select.outputs.state_group }}"),
                                              ("cancel-in-progress", "false")],
            ("opentofu-adoption.yml", "adopt"): [("group", "${{ needs.select.outputs.state_group }}"),
                                                 ("cancel-in-progress", "false")],
        })

    def test_plan_artifacts_expire_after_one_day(self):
        text = (WORKFLOWS / "opentofu-plan-stack.yml").read_text()
        self.assertEqual(re.findall(r"retention-days: (\d+)", text), ["1"])
        self.assertIn("path: ${{ runner.temp }}/stack-plan", text)

    def test_every_credential_step_passes_the_cloudflare_account_and_zone_ids(self):
        expected = {"TF_VAR_cloudflare_account_id: ${{ vars.CLOUDFLARE_ACCOUNT_ID }}",
                    "TF_VAR_cloudflare_zone_id: ${{ vars.CLOUDFLARE_ZONE_ID }}"}
        checked = 0
        for name in TRUSTED + ("opentofu-preview-pr.yml",):
            for job_name, job in jobs(name).items():
                if "\n    steps:\n" not in job:
                    continue
                for step in steps(job):
                    if "with-stack-credentials.sh" not in step:
                        continue
                    checked += 1
                    with self.subTest(workflow=name, job=job_name):
                        found = set(re.findall(r"^          (TF_VAR_cloudflare_\w+: .+)$", step, flags=re.MULTILINE))
                        self.assertEqual(found, expected)
        # Plan, preview, adoption, apply and the post-apply verification.
        self.assertEqual(checked, 5)

    def test_every_credential_step_passes_the_billing_email_and_names_its_stack(self):
        checked = 0
        for name in TRUSTED + ("opentofu-preview-pr.yml",):
            text = (WORKFLOWS / name).read_text()
            for job_name, job in jobs(name).items():
                if "\n    steps:\n" not in job:
                    continue
                for step in steps(job):
                    if "with-stack-credentials.sh" not in step:
                        continue
                    checked += 1
                    with self.subTest(workflow=name, job=job_name):
                        self.assertEqual(
                            re.findall(r"^          (ORGANIZATION_BILLING_EMAIL: .+)$", step, flags=re.MULTILINE),
                            ["ORGANIZATION_BILLING_EMAIL: ${{ vars.ORGANIZATION_BILLING_EMAIL }}"],
                        )
                        # The loader maps the billing email by stack ID, from the job or the workflow env.
                        self.assertTrue(re.search(r"^ {2,6}STACK_ID: \$\{\{ .+ \}\}$", job, flags=re.MULTILINE)
                                        or re.search(r"^  STACK_ID: \$\{\{ .+ \}\}$", text, flags=re.MULTILINE))
        self.assertEqual(checked, 5)

    def test_no_legacy_credential_names_remain(self):
        for name in TRUSTED:
            with self.subTest(workflow=name):
                text = (WORKFLOWS / name).read_text()
                self.assertNotRegex(text, r"B2_|OP_PLAN_|OP_DEPLOY_|OPENTOFU_PLAN_|OPENTOFU_DEPLOY_|capacitybara")



def steps(job):
    """Split a job into its steps, in order."""
    return re.split(r"^      - ", job.split("\n    steps:\n", 1)[1], flags=re.MULTILINE)[1:]


def step_index(job, text):
    matches = [index for index, step in enumerate(steps(job)) if text in step]
    assert len(matches) == 1, f"Expected one step containing {text!r}, found {len(matches)}."
    return matches[0]


class PreviewWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.entry = jobs("opentofu-preview.yml")
        self.preview = jobs("opentofu-preview-pr.yml")

    def test_previews_are_skipped_when_no_stacks_are_registered(self):
        gate = self.preview["gate"]
        self.assertIn("count: ${{ steps.pr.outputs.count }}", gate)
        # GitHub rejects an empty matrix, so the matrix job must be skipped rather than expanded.
        self.assertEqual(setting(self.preview["plan"], "if"),
                         "needs.gate.outputs.head != '' && needs.gate.outputs.count != '0'")
        # Rejected new registry entries still need a comment when nothing is planned.
        self.assertEqual(setting(self.preview["comment"], "if"),
                         "${{ !cancelled() && needs.gate.outputs.head != '' }}")
        self.assertEqual(setting(self.entry["preview"], "if"), "needs.select-prs.outputs.any == 'true'")

    def test_gate_selects_stacks_from_trusted_code_without_checking_out_the_pr(self):
        gate = self.preview["gate"]
        self.assertIn("matrix: ${{ steps.pr.outputs.matrix }}", gate)
        self.assertNotIn("stacks.py", gate)
        self.assertNotIn("ref:", gate)
        self.assertEqual(steps(gate)[step_index(gate, "preview.py select")].count("run:"), 1)

    def test_head_main_and_test_merge_parents_are_verified_before_planning(self):
        plan = self.preview["plan"]
        proposed = step_index(plan, "path: proposed")
        planning = step_index(plan, "with-stack-credentials.sh read bash trusted/.github/ci/preview-stack.sh")
        self.assertLess(step_index(plan, "Recheck eligibility before fetching"), proposed)
        final = steps(plan)[step_index(plan, "verify-merge proposed")]
        self.assertLess(final.index("preview.py verify-merge proposed"), final.index("preview.py recheck"))
        self.assertLess(proposed, step_index(plan, "verify-merge proposed"))
        self.assertLess(step_index(plan, "verify-merge proposed"), planning)
        self.assertIn("ref: ${{ needs.gate.outputs.merge }}", steps(plan)[proposed])
        self.assertIn("run: python3 .github/ci/preview.py select", self.preview["gate"])

    def test_only_the_plan_job_can_reach_opentofu_credentials(self):
        for name, workflow in (("opentofu-preview.yml", self.entry), ("opentofu-preview-pr.yml", self.preview)):
            for job_name, job in workflow.items():
                if (name, job_name) in {("opentofu-preview-pr.yml", "plan"), ("opentofu-preview.yml", "preview")}:
                    continue
                with self.subTest(workflow=name, job=job_name):
                    self.assertIsNone(setting(job, "environment"))
                    self.assertNotRegex(job, r"secrets\.|with-stack-credentials|OP_|R2_|id-token")
        self.assertEqual(setting(self.preview["plan"], "environment"), "${{ matrix.plan_environment }}")
        comment = self.preview["comment"]
        self.assertEqual(re.findall(r"^      ([a-z-]+): (read|write)$", comment.split("permissions:\n", 1)[1],
                                    flags=re.MULTILINE)[:2], [("contents", "read"), ("pull-requests", "write")])
        self.assertIn("needs: [gate, plan]", comment)

    def test_preview_plans_share_the_state_concurrency_group_without_cancellation(self):
        block = self.preview["plan"].split("concurrency:\n", 1)[1]
        self.assertEqual(re.findall(r"^      (group|cancel-in-progress): (.+)$", block, flags=re.MULTILINE)[:2],
                         [("group", "${{ matrix.state_group }}"), ("cancel-in-progress", "false")])

    def test_preview_artifacts_expire_after_one_day(self):
        text = (WORKFLOWS / "opentofu-preview-pr.yml").read_text()
        self.assertEqual(re.findall(r"retention-days: (\d+)", text), ["1"])
        self.assertIn("name: preview-${{ inputs.pr_number }}-${{ github.run_attempt }}-${{ matrix.id }}", text)

    def test_no_legacy_credential_names_remain(self):
        for name in ("opentofu-preview.yml", "opentofu-preview-pr.yml"):
            with self.subTest(workflow=name):
                text = (WORKFLOWS / name).read_text()
                self.assertNotRegex(text, r"B2_|OP_PLAN_|OP_DEPLOY_|OPENTOFU_PLAN_|OPENTOFU_DEPLOY_|capacitybara")

if __name__ == "__main__":
    unittest.main()
