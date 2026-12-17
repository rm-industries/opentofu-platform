"""Check the reusable OpenTofu workflows' guardrails. Workflows can't run here, so this reads them.

test_sample_client.py runs the same workflows end to end for the sample client.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from workflow_yaml import load


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
TRUSTED = ("opentofu-drift.yml", "opentofu-plan.yml", "opentofu-plan-stack.yml", "opentofu-apply.yml",
           "opentofu-apply-stack.yml", "opentofu-adoption.yml")
PREVIEW = ("opentofu-preview.yml", "opentofu-preview-pr.yml")
CREDENTIAL_STEP = "with-stack-credentials.sh"
TOKEN = ("${{ vars.OPENTOFU_CREDENTIAL_SOURCE == 'onepassword-service-account' && "
         "secrets.OP_SERVICE_ACCOUNT_TOKEN || '' }}")


def workflow(name):
    return load((WORKFLOWS / name).read_text())


def jobs(name):
    return workflow(name)["jobs"]


def needs(job):
    value = job.get("needs", [])
    return [value] if isinstance(value, str) else value


def credential_steps(names):
    for name in names:
        for job_name, job in jobs(name).items():
            for step in job.get("steps", []):
                if CREDENTIAL_STEP in step.get("run", ""):
                    yield name, job_name, job, step


def index(job, text):
    matches = [position for position, step in enumerate(job["steps"]) if text in json.dumps(step)]
    assert len(matches) == 1, f"Expected one step containing {text!r}, found {len(matches)}."
    return matches[0]


class TrustedWorkflowTest(unittest.TestCase):
    def test_planning_is_skipped_when_no_stacks_are_registered(self):
        with tempfile.TemporaryDirectory() as directory:
            client, output = Path(directory, "client"), Path(directory, "output")
            client.mkdir()
            (client / "opentofu-stacks.json").write_text("{}")
            result = subprocess.run([sys.executable, ROOT / ".github/ci/stacks.py", ""], cwd=client,
                                    env={**os.environ, "GITHUB_OUTPUT": str(output)}, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(outputs["count"], "0")
        plan = jobs("opentofu-plan.yml")
        self.assertEqual(plan["select"]["outputs"]["count"], "${{ steps.stacks.outputs.count }}")
        # GitHub rejects an empty matrix, so the matrix job must be skipped rather than expanded.
        self.assertEqual(plan["stack"]["if"], "needs.select.outputs.count != '0'")
        self.assertEqual(plan["stack"]["strategy"]["matrix"], "${{ fromJSON(needs.select.outputs.matrix) }}")

    def test_trusted_jobs_run_only_from_main(self):
        for name in TRUSTED + PREVIEW:
            for job_name, job in jobs(name).items():
                with self.subTest(workflow=name, job=job_name):
                    self.assertTrue(
                        str(job.get("if", "")).startswith("github.ref == 'refs/heads/main'") or needs(job),
                        "A trusted job must check main or depend on a job that does.",
                    )
        for name in TRUSTED + PREVIEW:
            with self.subTest(workflow=name):
                self.assertEqual(jobs(name)["platform"]["if"], "github.ref == 'refs/heads/main'")
        for name in ("opentofu-plan.yml", "opentofu-apply.yml", "opentofu-adoption.yml"):
            with self.subTest(workflow=name):
                self.assertEqual(jobs(name)["select"]["if"], "github.ref == 'refs/heads/main'")

    def test_credentials_come_only_from_the_plan_and_apply_environments(self):
        profiles = json.loads((ROOT / ".github/ci/credential-profiles.json").read_text())
        self.assertEqual({(p["plan_environment"], p["apply_environment"]) for p in profiles.values()},
                         {("tofu-plan", "tofu-apply")})
        environments = {job["environment"] for name in TRUSTED for job in jobs(name).values() if "environment" in job}
        self.assertEqual(environments, {
            "${{ inputs.plan_environment }}", "${{ inputs.apply_environment }}",
            "${{ needs.select.outputs.plan_environment }}", "${{ matrix.plan_environment }}",
        })
        apply = jobs("opentofu-apply-stack.yml")
        self.assertEqual(apply["apply"]["environment"], "${{ inputs.apply_environment }}")
        self.assertEqual(apply["verify"]["environment"], "${{ inputs.plan_environment }}")

    def test_every_workflow_declares_the_token_and_passes_it_explicitly(self):
        # secrets: inherit stops at the organization boundary, and clients are other organizations.
        for name in TRUSTED + PREVIEW:
            with self.subTest(workflow=name):
                document = workflow(name)
                self.assertEqual(list(document["on"]["workflow_call"]["secrets"]), ["OP_SERVICE_ACCOUNT_TOKEN"])
                self.assertFalse(document["on"]["workflow_call"]["secrets"]["OP_SERVICE_ACCOUNT_TOKEN"]["required"])
                for job_name, job in document["jobs"].items():
                    if "uses" in job:
                        self.assertEqual(job["secrets"],
                                         {"OP_SERVICE_ACCOUNT_TOKEN": "${{ secrets.OP_SERVICE_ACCOUNT_TOKEN }}"})
        checked = 0
        for name, job_name, job, step in credential_steps(TRUSTED + PREVIEW):
            with self.subTest(workflow=name, job=job_name):
                self.assertEqual(step["env"]["OP_SERVICE_ACCOUNT_TOKEN"], TOKEN)
                self.assertIn("environment", job)
                checked += 1
        self.assertEqual(checked, 6)

    def test_state_writers_share_a_state_concurrency_group_without_cancellation(self):
        groups = {}
        for name in ("opentofu-plan.yml", "opentofu-apply.yml", "opentofu-adoption.yml"):
            for job_name, job in jobs(name).items():
                if "concurrency" in job:
                    groups[(name, job_name)] = (job["concurrency"]["group"], job["concurrency"]["cancel-in-progress"])
        self.assertEqual(groups, {
            ("opentofu-plan.yml", "apply"): ("${{ matrix.state_group }}", False),
            ("opentofu-plan.yml", "stack"): ("${{ matrix.state_group }}", False),
            ("opentofu-apply.yml", "apply"): ("${{ needs.select.outputs.state_group }}", False),
            ("opentofu-adoption.yml", "adopt"): ("${{ needs.select.outputs.state_group }}", False),
        })

    def test_plan_artifacts_expire_after_one_day(self):
        uploads = [step["with"] for step in jobs("opentofu-plan-stack.yml")["plan"]["steps"]
                   if step.get("uses", "").startswith("actions/upload-artifact@")]
        self.assertEqual([(upload["retention-days"], upload["path"]) for upload in uploads],
                         [(1, "${{ runner.temp }}/stack-plan"), (1, "${{ runner.temp }}/${{ inputs.stack_id }}.json")])

    def test_every_credential_step_passes_the_cloudflare_account_and_zone_ids(self):
        checked = 0
        for name, job_name, _, step in credential_steps(TRUSTED + ("opentofu-preview-pr.yml",)):
            with self.subTest(workflow=name, job=job_name):
                self.assertEqual(
                    {key: value for key, value in step["env"].items() if key.startswith("TF_VAR_cloudflare_")},
                    {"TF_VAR_cloudflare_account_id": "${{ vars.CLOUDFLARE_ACCOUNT_ID }}",
                     "TF_VAR_cloudflare_zone_id": "${{ vars.CLOUDFLARE_ZONE_ID }}"},
                )
                checked += 1
        # Plan, drift, preview, adoption, apply and the post-apply verification.
        self.assertEqual(checked, 6)

    def test_every_credential_step_passes_the_billing_email_and_names_its_stack(self):
        checked = 0
        for name, job_name, job, step in credential_steps(TRUSTED + ("opentofu-preview-pr.yml",)):
            with self.subTest(workflow=name, job=job_name):
                self.assertEqual(step["env"]["ORGANIZATION_BILLING_EMAIL"], "${{ vars.ORGANIZATION_BILLING_EMAIL }}")
                # The loader maps the billing email by stack ID, from the job or the workflow env.
                stack_id = {**workflow(name).get("env", {}), **job.get("env", {})}.get("STACK_ID", "")
                self.assertRegex(stack_id, r"^\$\{\{ .+ \}\}$")
                checked += 1
        self.assertEqual(checked, 6)

    def test_no_legacy_credential_names_remain(self):
        for name in TRUSTED + PREVIEW:
            with self.subTest(workflow=name):
                self.assertNotRegex((WORKFLOWS / name).read_text(),
                                    r"B2_(?!STATE_(?:ENDPOINT|REGION)\b)|OP_PLAN_|OP_DEPLOY_|OPENTOFU_PLAN_|OPENTOFU_DEPLOY_|capacitybara")


class PreviewWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.entry = jobs("opentofu-preview.yml")
        self.preview = jobs("opentofu-preview-pr.yml")

    def test_previews_are_skipped_when_no_stacks_are_registered(self):
        self.assertEqual(self.preview["gate"]["outputs"]["count"], "${{ steps.pr.outputs.count }}")
        # GitHub rejects an empty matrix, so the matrix job must be skipped rather than expanded.
        self.assertEqual(self.preview["plan"]["if"], "needs.gate.outputs.head != '' && needs.gate.outputs.count != '0'")
        # Rejected new registry entries still need a comment when nothing is planned.
        self.assertEqual(self.preview["comment"]["if"], "${{ !cancelled() && needs.gate.outputs.head != '' }}")
        self.assertEqual(self.entry["preview"]["if"], "needs.select-prs.outputs.any == 'true'")

    def test_gate_selects_stacks_from_trusted_code_without_checking_out_the_pr(self):
        gate = self.preview["gate"]
        self.assertEqual(gate["outputs"]["matrix"], "${{ steps.pr.outputs.matrix }}")
        self.assertNotIn("stacks.py", json.dumps(gate))
        # The only checkout with a ref is the platform's, at the called commit.
        refs = [step["with"]["ref"] for step in gate["steps"] if "ref" in step.get("with", {})]
        self.assertEqual(refs, ["${{ needs.platform.outputs.sha }}"])
        self.assertEqual(gate["steps"][index(gate, "preview.py select")]["run"],
                         "python3 .opentofu-platform/.github/ci/preview.py select")

    def test_head_main_and_test_merge_parents_are_verified_before_planning(self):
        plan = self.preview["plan"]
        proposed = index(plan, '"path": "proposed"')
        planning = index(plan, f"{CREDENTIAL_STEP} read bash .opentofu-platform/.github/ci/preview-stack.sh")
        self.assertLess(index(plan, "Recheck eligibility before fetching"), proposed)
        final = plan["steps"][index(plan, "verify-merge proposed")]["run"]
        self.assertLess(final.index("preview.py verify-merge proposed"), final.index("preview.py recheck"))
        self.assertLess(proposed, index(plan, "verify-merge proposed"))
        self.assertLess(index(plan, "verify-merge proposed"), planning)
        self.assertEqual(plan["steps"][proposed]["with"]["ref"], "${{ needs.gate.outputs.merge }}")

    def test_the_registry_and_client_configuration_come_from_main_not_the_test_merge(self):
        plan = self.preview["plan"]
        self.assertEqual(plan["env"]["OPENTOFU_CLIENT_ROOT"], "trusted")
        trusted = plan["steps"][index(plan, '"path": "trusted"')]
        self.assertNotIn("ref", trusted["with"])
        self.assertEqual(plan["steps"][index(plan, "setup-opentofu")]["with"]["tofu_version_file"],
                         "trusted/.opentofu-version")

    def test_only_the_plan_job_can_reach_opentofu_credentials(self):
        for name, workflow_jobs in (("opentofu-preview.yml", self.entry), ("opentofu-preview-pr.yml", self.preview)):
            for job_name, job in workflow_jobs.items():
                if (name, job_name) in {("opentofu-preview-pr.yml", "plan"), ("opentofu-preview.yml", "preview")}:
                    continue
                with self.subTest(workflow=name, job=job_name):
                    self.assertNotIn("environment", job)
                    text = json.dumps(job)
                    self.assertNotRegex(text, r"secrets\.|with-stack-credentials|OP_|B2_|R2_")
                    # Only the platform job asks for an OIDC token, to resolve the called commit.
                    self.assertEqual("id-token" in text, job_name == "platform")
        self.assertEqual(self.preview["plan"]["environment"], "${{ matrix.plan_environment }}")
        comment = self.preview["comment"]
        self.assertEqual(comment["permissions"], {"contents": "read", "pull-requests": "write"})
        self.assertEqual(comment["needs"], ["platform", "gate", "plan"])

    def test_the_fork_notice_holds_no_credentials_and_runs_no_pr_code(self):
        notice = self.entry["fork-notice"]
        self.assertNotIn("environment", notice)
        self.assertNotIn("needs", notice)
        self.assertEqual(notice["permissions"], {"pull-requests": "write"})
        self.assertIn("github.event_name == 'pull_request_target'", notice["if"])
        # No checkout or action runs, so no PR file is ever read, and no PR-controlled text reaches the script.
        self.assertTrue(all("uses" not in step for step in notice["steps"]))
        text = json.dumps(notice)
        self.assertNotRegex(text, r"secrets\.|id-token|OP_|B2_|R2_|head\.ref|\.title|\.body|head\.label")
        for step in notice["steps"]:
            self.assertNotIn("${{", step["run"])

    def test_preview_plans_share_the_state_concurrency_group_without_cancellation(self):
        concurrency = self.preview["plan"]["concurrency"]
        self.assertEqual((concurrency["group"], concurrency["cancel-in-progress"]), ("${{ matrix.state_group }}", False))

    def test_preview_artifacts_expire_after_one_day(self):
        uploads = [step["with"] for step in self.preview["plan"]["steps"]
                   if step.get("uses", "").startswith("actions/upload-artifact@")]
        self.assertEqual([(upload["retention-days"], upload["name"]) for upload in uploads],
                         [(1, "preview-${{ inputs.pr_number }}-${{ github.run_attempt }}-${{ matrix.id }}")])


class ValidateWorkflowTest(unittest.TestCase):
    def test_every_check_runs_on_pull_requests_pushes_to_main_and_release_tags(self):
        validate = workflow("validate.yml")
        self.assertEqual(validate["on"], {"pull_request": None, "push": {"branches": ["main"], "tags": ["v*"]}})
        self.assertEqual(set(validate["jobs"]),
                         {"formatting-and-opentofu", "unit-tests", "minimum-opentofu", "sample-client", "secret-scanning"})
        for job_name, job in validate["jobs"].items():
            with self.subTest(job_name):
                self.assertNotIn("if", job)

    def test_secret_scanning_scans_the_whole_history_when_there_is_no_pull_request(self):
        run = jobs("validate.yml")["secret-scanning"]["steps"][-1]["run"]
        self.assertIn('if [ -n "$PR_BASE_SHA" ]; then', run)
        self.assertIn('--log-opts="$PR_BASE_SHA..$PR_HEAD_SHA" .', run)
        self.assertIn('"$RUNNER_TEMP/gitleaks" git --redact=100 --no-banner .\n', run)


if __name__ == "__main__":
    unittest.main()
