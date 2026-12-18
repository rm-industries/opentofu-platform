"""The sample client in examples/client, run through the reusable workflows' published interface.

The client's own caller workflows call the platform at a tag. The harness checks each call against the called
workflow's declared inputs, secrets and permissions, then runs the platform's jobs with a fake `op`, `gh` and
`tofu`, so the plan, the preview and the policy run end to end without any credential.
"""

import base64
import html
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import registry_fixture  # noqa: F401  Puts the CI modules on the import path.
from test_organization_settings import ENABLED, SETTINGS, organization_plan
from test_website_hosting_plan import ACCOUNT, ACCOUNT_SECRET, ZONE, resource
from test_website_staging_plan import HIDDEN, staging_plan
from workflow_harness import PLATFORM_REPOSITORY, PLATFORM_SHA, Harness, WorkflowError
from workflow_yaml import load


ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT / "examples/client"
CALLERS = CLIENT / ".github/workflows"
REPOSITORY = "example-org/infrastructure"
MAIN = "1" * 40
BILLING_EMAIL = "billing@example.com"
WEBSITE_ROOT = "stacks/website/example.com"
ORGANIZATION_ROOT = "stacks/github/organization"
ZONE_ROOT = "stacks/cloudflare/zone/example.com"
REPOSITORIES_ROOT = "stacks/github/repositories"
# Every registered stack: its ID and root, in registry order.
STACKS = {"example-zone": ZONE_ROOT, "github-repositories": REPOSITORIES_ROOT,
          "github-organization": ORGANIZATION_ROOT, "example-website": WEBSITE_ROOT}
# The bootstrap sets every variable and the token on the tofu-plan and tofu-apply environments, none on the
# repository.
VARIABLES = {}
SHARED = {
    "OPENTOFU_CREDENTIAL_SOURCE": "onepassword-service-account",
    "R2_STATE_ENDPOINT": "https://fixture-account.r2.cloudflarestorage.com",
    "R2_STATE_REGION": "auto",
    "CLOUDFLARE_ACCOUNT_ID": ACCOUNT,
    "CLOUDFLARE_ZONE_ID": ZONE,
}
ENVIRONMENTS = {
    "tofu-plan": {"vars": {**SHARED, "OP_ENVIRONMENT_ID": "fixture-plan-environment",
                           "ORGANIZATION_BILLING_EMAIL": BILLING_EMAIL},
                  "secrets": {"OP_SERVICE_ACCOUNT_TOKEN": "fixture-plan-token"}},
    "tofu-apply": {"vars": {**SHARED, "OP_ENVIRONMENT_ID": "fixture-deploy-environment",
                            "ORGANIZATION_BILLING_EMAIL": BILLING_EMAIL},
                   "secrets": {"OP_SERVICE_ACCOUNT_TOKEN": "fixture-deploy-token"}},
}


def zone_plan():
    """The zone stack's first plan: the zone's settings and its email-refusing records are created."""
    def record(name, values):
        return resource(f"cloudflare_dns_record.{name}", ["create"], None,
                        {"zone_id": ZONE, "proxied": False, "ttl": 1, "priority": None, **values},
                        {"id": True, "created_on": True, "modified_on": True})

    def setting(name, value):
        return resource(f"cloudflare_zone_setting.{name}", ["create"], None,
                        {"zone_id": ZONE, "setting_id": name, "value": value}, {"id": True})

    return {
        "format_version": "1.2", "terraform_version": "1.13.11", "errored": False, "complete": True,
        "resource_changes": [
            resource("cloudflare_zone_dnssec.zone", ["create"], None, {"zone_id": ZONE, "status": "active"},
                     {"id": True}),
            setting("ssl", "strict"), setting("always_use_https", "on"), setting("min_tls_version", "1.2"),
            record("spf", {"name": "example.com", "type": "TXT", "content": '"v=spf1 -all"'}),
            record("null_mx", {"name": "example.com", "type": "MX", "content": ".", "priority": 0}),
            record("dmarc", {"name": "_dmarc.example.com", "type": "TXT", "content": '"v=DMARC1; p=reject;"'}),
        ],
    }


def repositories_plan():
    """The repositories stack after adopting this repository: nothing to change."""
    repository = {"name": "infrastructure", "visibility": "public", "has_issues": True, "has_wiki": True}
    return {
        "format_version": "1.2", "terraform_version": "1.13.11", "errored": False, "complete": True,
        "resource_changes": [resource("github_repository.infrastructure", ["no-op"], repository, repository)],
    }


# The plan each sample stack's fake `tofu` returns. SampleClientStackTest keeps them in step with the stacks.
FIXTURE_PLANS = {
    ZONE_ROOT: zone_plan,
    REPOSITORIES_ROOT: repositories_plan,
    WEBSITE_ROOT: staging_plan,
    ORGANIZATION_ROOT: lambda: organization_plan(["update"], SETTINGS, ENABLED),
}


def github(event_name, sha=MAIN):
    return {"repository": REPOSITORY, "repository_id": 321, "sha": sha, "ref": "refs/heads/main",
            "event_name": event_name, "run_id": 7001, "run_attempt": 1, "token": "fixture-github-token"}


class SampleClientHarness(unittest.TestCase):
    def harness(self, event_name, sha=MAIN):
        harness = Harness(self, CLIENT, github(event_name, sha), VARIABLES, ENVIRONMENTS)
        harness.plans = {root: plan() for root, plan in FIXTURE_PLANS.items()}
        return harness


class SampleClientPlanTest(SampleClientHarness):
    def plan(self, stack_id=""):
        harness = self.harness("workflow_dispatch")
        harness.gh_responses = {f"repos/{REPOSITORY}/branches/main": {"commit": {"sha": MAIN}}}
        outputs = harness.call(CALLERS / "opentofu-plan.yml", "plan", inputs={"stack_id": stack_id})
        return harness, outputs

    def test_environment_summary_and_logs(self):
        plan = staging_plan()
        plan["resource_changes"].append(resource(
            "render_web_service.example", ["update"],
            {"env_vars": {"SETTING": {"value": "old-marker"}}},
            {"env_vars": {"SETTING": {"value": "new-marker"}}},
        ))
        plan["resource_changes"].append(resource(
            "example_copy.main", ["update"], {"copy": "old-marker"}, {"copy": "new-marker"},
        ))
        with patch.dict(FIXTURE_PLANS, {WEBSITE_ROOT: lambda: plan}):
            harness, _ = self.plan("example-website")
        summary = (harness.root / "summary.md").read_text()
        self.assertIn("SETTING", summary)
        for output in [summary, *(path.read_text() for path in harness.root.glob("*.log"))]:
            self.assertNotIn("old-marker", output)
            self.assertNotIn("new-marker", output)

    def test_every_registered_stack_is_selected_planned_and_classified(self):
        harness, outputs = self.plan()
        self.assertEqual(outputs["count"], "4")
        matrix = json.loads(outputs["matrix"])["include"]
        self.assertEqual({stack["id"]: stack["root"] for stack in matrix}, STACKS)
        for stack_id in STACKS:
            with self.subTest(stack_id):
                artifact = harness.artifacts / f"{stack_id}-plan-1"
                provenance = json.loads((artifact / "provenance.json").read_text())
                # The repositories stack has adopted this repository and has nothing to change, so it saves no plan.
                unchanged = stack_id == "github-repositories"
                self.assertEqual(provenance["policy"], "no-changes" if unchanged else "routine")
                if unchanged:
                    self.assertRegex(provenance["fingerprint"], r"^[a-f0-9]{64}$")
                self.assertEqual((artifact / "plan.tfplan").is_file(), not unchanged)
        summary = (harness.root / "summary.md").read_text()
        self.assertIn("### OpenTofu saved plan for `example-website`", summary)
        self.assertIn("### OpenTofu saved plan for `github-organization`", summary)
        self.assertIn("Stack ID `example-website` · Plan run ID `7001`", summary)
        self.assertNotIn(ACCOUNT_SECRET, summary)
        self.assertNotIn(BILLING_EMAIL, summary)

    def test_state_backend_is_independent_of_the_github_provider(self):
        variables = ENVIRONMENTS["tofu-plan"]["vars"]
        for backend, endpoint, region in (("R2", "https://fixture-account.r2.cloudflarestorage.com", "auto"),
                                          ("B2", "https://s3.example.com", "us-west-004")):
            with self.subTest(backend=backend), patch.dict(variables):
                if backend == "B2":
                    del variables["R2_STATE_ENDPOINT"], variables["R2_STATE_REGION"]
                    variables.update(B2_STATE_ENDPOINT=endpoint, B2_STATE_REGION=region)
                harness, _ = self.plan("github-repositories")
                [plan] = [entry for entry in harness.log("tofu") if entry["command"] == "plan"]
                self.assertEqual((plan["state_endpoint"], plan["state_region"]), (endpoint, region))
                config = (Path(plan["stack"]) / "versions.tf").read_text()
                self.assertRegex(config, r'key\s+= "github/repositories/terraform.tfstate"')
                self.assertRegex(config, r'passphrase\s+= var.shared_state_passphrase')
                self.assertRegex(config, r'state\s*\{[^}]*enforced\s+= true')

    def test_github_environment_saves_the_same_plan_without_invoking_op(self):
        values = {"R2_STATE_ACCESS_KEY_ID": "fixture-state-key", "R2_STATE_SECRET_ACCESS_KEY": "fixture-state-secret",
                  "TOFU_STATE_PASSPHRASE": "fixture-state-passphrase", "CLOUDFLARE_API_TOKEN": "private-zone-token"}
        original, _ = self.plan("example-zone")
        role = ENVIRONMENTS["tofu-plan"]
        with patch.dict(role["vars"], OPENTOFU_CREDENTIAL_SOURCE="github-environment"), \
                patch.dict(role["secrets"], OPENTOFU_CREDENTIALS=json.dumps(values)):
            direct, _ = self.plan("example-zone")
        self.assertFalse(direct.log("op"))
        plan = "example-zone-plan-1/plan.tfplan"
        self.assertEqual((original.artifacts / plan).read_bytes(), (direct.artifacts / plan).read_bytes())
        for path in [direct.root / "summary.md", *direct.artifacts.rglob("*")]:
            if path.is_file():
                for value in values.values():
                    self.assertNotIn(value.encode(), path.read_bytes())

    def test_both_sources_apply_the_saved_plan_privately(self):
        harness, _ = self.plan("example-zone")
        ci = ROOT / ".github/ci"
        values = {"R2_STATE_ACCESS_KEY_ID": "fixture-state-key", "R2_STATE_SECRET_ACCESS_KEY": "fixture-state-secret",
                  "TOFU_STATE_PASSPHRASE": "fixture-state-passphrase", "CLOUDFLARE_API_TOKEN": "fixture-cloudflare-token"}
        for source in ("onepassword-service-account", "github-environment"):
            with self.subTest(source=source):
                folder = harness.root / source
                shutil.copytree(harness.artifacts / "example-zone-plan-1", folder)
                summary = harness.root / f"{source}.md"
                env = {**SHARED, "PATH": f"{ROOT}/tests/fakes:{os.environ['PATH']}", "FAKE_LOGS": str(harness.root),
                       "FAKE_TOFU_PLANS": str(harness.root / "plans.json"), "STACK_ID": "example-zone",
                       "STACK_ROOT": str(CLIENT / ZONE_ROOT), "TF_VAR_cloudflare_zone_id": ZONE,
                       "CREDENTIAL_PROFILE": "cloudflare-zone", "CREDENTIAL_SOURCE": source,
                       "OP_ENVIRONMENT_ID": "deploy", "OP_SERVICE_ACCOUNT_TOKEN": "fixture-deploy-token",
                       "OPENTOFU_CREDENTIALS": json.dumps(values), "APPLY_DIR": str(folder), "GITHUB_SHA": MAIN,
                       "PLAN_RUN_ID": "7001", "PLAN_ARTIFACT_ID": "901", "GITHUB_STEP_SUMMARY": str(summary)}
                result = subprocess.run(["bash", ci / "with-stack-credentials.sh", "write", "bash",
                                         ci / "apply-stack.sh"], env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(harness.log("tofu")[-1]["command"], "apply")
                self.assertFalse(folder.exists())
                self.assertIn("Applied reviewed run 7001", summary.read_text())
                for value in values.values():
                    self.assertNotIn(value, result.stdout + result.stderr + summary.read_text())

    def test_push_collects_all_plans_before_holding_unreviewed_changes(self):
        harness = self.harness("push")
        harness.gh_responses = {f"repos/{REPOSITORY}/branches/main": {"commit": {"sha": MAIN}}}
        with self.assertRaisesRegex(WorkflowError, "Automatic apply held"):
            harness.call(CALLERS / "opentofu-plan.yml", "plan", inputs={"stack_id": ""})
        self.assertEqual([row["command"] for row in harness.log("tofu")
                          if row["command"] in ("plan", "apply")], ["plan"] * len(STACKS))

    def test_partial_failure_verifies_both_states_without_replaying_apply(self):
        harness = self.harness("push")
        name = "opentofu-apply-stack.yml"
        document = load((ROOT / ".github/workflows" / name).read_text())
        registry = json.loads((CLIENT / "opentofu-stacks.json").read_text())

        def verify(stack, result):
            inputs = {**registry[stack], "stack_id": stack, "plan_environment": "tofu-plan",
                      "verify_credentials_only": False}
            visible = {"platform": {"result": "success", "outputs": {
                "repository": PLATFORM_REPOSITORY, "sha": PLATFORM_SHA}}, "apply": {"result": result}}
            harness.job(name, document, "verify", document["jobs"]["verify"], inputs, {}, visible)

        verify("github-repositories", "success")
        with self.assertRaisesRegex(WorkflowError, "Fresh read-only verification found differences"):
            verify("example-zone", "failure")
        summary = (harness.root / "summary.md").read_text()
        self.assertIn("github-repositories", summary)
        self.assertIn("example-zone", summary)
        self.assertIn("Operator recovery", summary)
        self.assertIn("cloudflare_zone_dnssec.zone", html.unescape(summary))
        self.assertEqual([row["command"] for row in harness.log("tofu")
                          if row["command"] in ("plan", "apply")], ["plan", "plan"])

    def test_one_stack_can_be_selected(self):
        harness, outputs = self.plan("example-website")
        self.assertEqual(outputs["count"], "1")
        self.assertEqual(sorted(path.name for path in harness.artifacts.iterdir()), ["example-website-plan-1"])

    def test_stacks_plan_in_the_client_with_the_plan_environments_credentials_and_pinned_scripts(self):
        harness, _ = self.plan()
        planned = [Path(entry["stack"]) for entry in harness.log("tofu") if entry["command"] == "plan"]
        # Each stack plans in the job's client checkout, never in the platform checkout.
        self.assertEqual(sorted(path.relative_to(harness.root).parts[1:] for path in planned),
                         sorted(tuple(root.split("/")) for root in STACKS.values()))
        self.assertEqual({(entry["environment"], entry["token"]) for entry in harness.log("op")},
                         {("fixture-plan-environment", "fixture-plan-token")})
        platform = [checkout for checkout in harness.checkouts if checkout[0] == PLATFORM_REPOSITORY]
        self.assertEqual({(ref, path) for _, ref, path in platform}, {(PLATFORM_SHA, ".opentofu-platform")})
        # The automatic apply runs only after a push.
        self.assertIn(("opentofu-plan.yml", "apply", "skipped", None), harness.jobs)

    def test_only_jobs_in_the_plan_environment_receive_the_token(self):
        harness, _ = self.plan()
        environments = {(name, job): environment for name, job, environment, _ in harness.jobs
                        if environment != "skipped"}
        self.assertEqual(environments[("opentofu-plan-stack.yml", "plan")], "tofu-plan")
        for job in (("opentofu-plan.yml", "platform"), ("opentofu-plan.yml", "select"),
                    ("opentofu-plan-stack.yml", "platform")):
            self.assertIsNone(environments[job])


USER = {"login": "example-dev", "id": 501, "type": "User"}
GIT = ["git", "-c", "user.name=Example Dev", "-c", "user.email=dev@example.com", "-c", "commit.gpgsign=false"]


class SampleClientPullRequest(SampleClientHarness):
    """A same-repository PR in a git copy of the sample client, previewed through the preview caller."""

    client = CLIENT

    # The files the sample PR edits, relative to the client. Each gets one appended comment line.
    changes = (f"{ORGANIZATION_ROOT}/organization.tf",)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        origin = Path(directory.name, "origin")
        shutil.copytree(self.client, origin)

        def git(*args):
            return subprocess.run([*GIT, "-C", str(origin), *args], check=True, capture_output=True,
                                  text=True).stdout.strip()

        git("init", "--quiet", "--initial-branch=main")
        git("add", "--all")
        git("commit", "--quiet", "--message", "Main")
        self.base = git("rev-parse", "HEAD")
        git("switch", "--quiet", "--create", "change")
        self.edit(origin)
        git("add", "--all")
        git("commit", "--quiet", "--message", "Change")
        self.head = git("rev-parse", "HEAD")
        # GitHub's PR file list, from the real diff.
        self.files = [{"filename": name} for name in git("diff", "--name-only", self.base, self.head).splitlines()]
        # GitHub's contents API for each changed workflow, at the base and the head.
        self.contents = {
            f"repos/{REPOSITORY}/contents/{file['filename']}?ref={ref}": {
                "encoding": "base64",
                "content": base64.b64encode(git("show", f"{ref}:{file['filename']}").encode()).decode(),
            }
            for file in self.files if file["filename"].startswith(".github/workflows/") for ref in (self.base, self.head)
        }
        git("switch", "--quiet", "main")
        git("merge", "--quiet", "--no-ff", "--message", "Test merge", "change")
        self.merge, self.tree = git("rev-parse", "HEAD"), git("rev-parse", "HEAD^{tree}")
        self.origin = origin

    def edit(self, origin):
        for path in self.changes:
            with (origin / path).open("a") as config:
                config.write("\n# The PR's change.\n")

    def preview(self, head_repository_id=321, action="opened", comments=()):
        harness = self.last_harness = self.harness("pull_request_target", sha=self.base)
        harness.client = self.client
        if getattr(self, "website_plan", None):
            harness.plans[WEBSITE_ROOT] = self.website_plan
        harness.proposed = (self.origin, self.merge)
        pull = {
            "number": 12, "state": "open", "user": USER, "mergeable": True, "merge_commit_sha": self.merge,
            "changed_files": len(self.files),
            "head": {"sha": self.head, "repo": {"id": head_repository_id}}, "base": {"ref": "main", "repo": {"id": 321}},
        }
        (harness.root / "event.json").write_text(json.dumps({"action": action, "pull_request": pull, "sender": USER}))
        registry = (self.origin / "opentofu-stacks.json").read_bytes()
        harness.gh_responses = {
            f"repos/{REPOSITORY}/pulls/12": pull,
            f"repos/{REPOSITORY}/git/ref/heads/main": {"object": {"sha": self.base}},
            f"repos/{REPOSITORY}/collaborators/example-dev/permission": {"user": {"id": 501}, "permission": "write"},
            f"repos/{REPOSITORY}/issues/12/comments": [list(comments)],
            f"repos/{REPOSITORY}/pulls/12/files?per_page=100": [self.files],
            f"repos/{REPOSITORY}/git/commits/{self.merge}": {
                "parents": [{"sha": self.base}, {"sha": self.head}], "tree": {"sha": self.tree}},
            f"repos/{REPOSITORY}/contents/opentofu-stacks.json?ref={self.merge}": {
                "encoding": "base64", "content": base64.b64encode(registry).decode()},
            **self.contents,
        }
        harness.call(CALLERS / "opentofu-preview.yml", "preview")
        return harness


class SampleClientPreviewTest(SampleClientPullRequest):
    """A same-repository PR changes the organization stack. Main's four stacks are previewed in one comment."""

    def test_the_pr_preview_renders_each_stack_and_its_policy_into_one_comment(self):
        harness = self.preview()
        writes = harness.log("gh")
        self.assertEqual([write[:3] for write in writes],
                         [[f"repos/{REPOSITORY}/issues/12/comments", "--method", "POST"]])
        body = writes[0][4].split("=", 1)[1]
        self.assertIn("### OpenTofu stack preview", body)
        self.assertIn(f"Head `{self.head}` · Base `{self.base}`", body)
        for stack_id in ("example-zone", "github-organization", "example-website"):
            self.assertIn(f"#### {stack_id} · changes", body)
        self.assertIn("#### github-repositories · no changes", body)
        self.assertEqual(body.count("Preview ID `"), 3)
        self.assertIn("**Create** <code>&quot;cloudflare&#95;ruleset.redirects&quot;</code>", body)
        self.assertIn("| host <code>example.com</code> | <code>&quot;redirect&quot;</code> | <code>301</code>", body)
        self.assertIn("**Update** <code>&quot;github&#95;organization&#95;settings.this&quot;</code>", body)
        # The website's non-production deployment and its Access gate, with the emails and secrets hidden.
        self.assertIn("**Create** <code>&quot;cloudflare&#95;zero&#95;trust&#95;access&#95;application.staging&quot;</code>",
                      body)
        self.assertIn("| domain | — | <code>&quot;dev.example.com&quot;</code> |", body)
        self.assertIn("| decision | — | <code>&quot;non&#95;identity&quot;</code> |", body)
        for hidden in HIDDEN:
            self.assertNotIn(hidden, body)
        evidence = json.loads(re.search(r"<!-- opentofu-evidence (.*) -->", body)[1])
        self.assertEqual((evidence["merge"], evidence["tree"]), (self.merge, self.tree))
        self.assertTrue(all(re.fullmatch("[a-f0-9]{64}", stack["fingerprint"])
                            for stack in evidence["stacks"].values()))
        for secret in (ACCOUNT_SECRET, BILLING_EMAIL, "fixture-state-passphrase", "fixture-plan-token"):
            self.assertNotIn(secret, body)

    def test_the_preview_plans_the_test_merge_with_plan_credentials_only(self):
        harness = self.preview()
        planned = [Path(entry["stack"]) for entry in harness.log("tofu") if entry["command"] == "plan"]
        self.assertEqual(sorted(path.relative_to(harness.root).parts[1:] for path in planned),
                         sorted(("proposed", *root.split("/")) for root in STACKS.values()))
        self.assertEqual({(entry["environment"], entry["token"]) for entry in harness.log("op")},
                         {("fixture-plan-environment", "fixture-plan-token")})
        self.assertEqual({environment for name, job, environment, _ in harness.jobs
                          if (name, job) == ("opentofu-preview-pr.yml", "plan")}, {"tofu-plan"})

    def test_environment_changes(self):
        from reviewed_plan import render_change

        old = {"env_vars": {"SETTING": {"value": "old-marker"}}}
        new = {"env_vars": {"SETTING": {"value": "new-marker"}}}
        for actions, before, after, status in (
            (["create"], None, new, "added"),
            (["update"], old, new, "changed"),
            (["update"], old, {"env_vars": {}}, "removed"),
            (["delete"], old, None, "removed"),
            (["delete", "create"], old, new, "changed"),
        ):
            with self.subTest(actions=actions, status=status):
                summary = render_change({"address": "render_web_service.example", "type": "render_web_service",
                                         "change": {"actions": actions, "before": before, "after": after}})
                self.assertNotIn("marker", summary)
                self.assertIn('SETTING&quot;</code>: ' + status, summary)

    def test_environment_fallback_and_copies(self):
        from reviewed_plan import render_change

        change = resource("render_web_service.example", ["update"], {"config": None},
                          {"config": {"env_vars": {"SETTING": {"value": "fixture-marker"}}},
                           "copy": "fixture-marker"})
        summary = render_change(change)
        self.assertNotIn("marker", summary)
        self.assertEqual(summary.count("_sensitive_"), 2)

    def test_environment_preview_binds_hidden_values(self):
        self.website_plan = staging_plan()
        service = resource("render_web_service.example", ["update"],
                           {"env_vars": {"SETTING": {"value": "old-marker"}}},
                           {"env_vars": {"SETTING": {"value": "new-marker"}}})
        service["provider_name"] = "registry.opentofu.org/example/example"
        copy = resource("example_copy.main", ["create"], None, {"copy": "old-marker"})
        copy["provider_name"] = service["provider_name"]
        self.website_plan["resource_changes"].extend([copy, service])

        def evidence():
            body = self.preview().log("gh")[0][4]
            self.assertIn("SETTING", body)
            self.assertNotIn("marker", body)
            return json.loads(re.search(r"<!-- opentofu-evidence (.*) -->", body)[1])["stacks"]

        original = evidence()
        service["change"]["after"]["env_vars"]["SETTING"]["value"] = "other-marker"
        self.assertNotEqual(original, evidence())

    def test_delete_hides_unmarked_copy_of_sensitive_input(self):
        from reviewed_plan import render_change

        sentinel = "fixture-delete-secret"
        resource = {"address": "terraform_data.example", "type": "terraform_data", "change": {
            "actions": ["delete"], "before": {"input": sentinel, "output": sentinel, "id": "public-id"},
            "before_sensitive": {"input": True}, "after": None,
        }}
        summary = render_change(resource)
        self.assertNotIn(sentinel, summary)
        self.assertIn("public-id", summary)

    def test_unfamiliar_resource_shows_nested_changes_and_changed_output(self):
        from html import unescape
        from test_website_hosting_plan import resource

        self.website_plan = staging_plan()
        widget = resource(
            "example_widget.main", ["update"],
            {"nodes": [{"size": "small", "token": "old-secret", "obsolete": 1}]},
            {"nodes": [{"size": "large", "token": "new-secret"}]},
            unknown={"nodes": [{"endpoint": True}]},
            before_sensitive={"nodes": [{"token": True}]},
        )
        widget["provider_name"] = "registry.opentofu.org/example/example"
        self.website_plan["resource_changes"].append(widget)
        self.website_plan["output_changes"] = {
            "endpoint": {"actions": ["create"], "after": "private-output", "after_sensitive": True},
        }
        body = unescape(self.preview().log("gh")[0][4])
        self.assertIn('**Update** <code>"example_widget.main"</code>', body)
        self.assertIn("nodes[0].size", body)
        self.assertIn("The plan has unknown material values.", body)
        self.assertIn('<code>"small"</code> → <code>"large"</code>', body)
        self.assertIn("→ _known after apply_", body)
        self.assertIn("→ _absent_", body)
        self.assertIn('Create root output <code>"endpoint"</code>', body)
        for secret in ("old-secret", "new-secret", "private-output"):
            self.assertNotIn(secret, body)

    def test_a_change_outside_the_stacks_ownership_is_previewed_as_blocked_with_the_reason(self):
        from plan_policy import HOSTING_APPLY_BLOCK
        from test_website_hosting_plan import resource

        plan = staging_plan()
        plan["resource_changes"].append(resource("github_repository.website", ["create"], None, {"name": "x"}))
        self.website_plan = plan
        body = self.preview().log("gh")[0][4]
        website = body[body.index("#### example-website"):]
        self.assertIn(HOSTING_APPLY_BLOCK, website)
        self.assertNotIn(HOSTING_APPLY_BLOCK, body[:body.index("#### example-website")])

    def test_a_fork_pr_gets_no_preview_or_plan_and_a_comment_says_why(self):
        harness = self.preview(head_repository_id=999)
        self.assertIn(("opentofu-preview.yml", "preview", "skipped", None), harness.jobs)
        self.assertEqual((harness.log("op"), harness.log("tofu")), ([], []))
        self.assertEqual([checkout for checkout in harness.checkouts if checkout[1] not in (None, PLATFORM_SHA)], [])
        writes = harness.log("gh")
        self.assertEqual([write[:3] for write in writes],
                         [[f"repos/{REPOSITORY}/issues/12/comments", "--method", "POST"]])
        body = writes[0][4].split("=", 1)[1]
        self.assertIn("fork", body)
        self.assertIn("No OpenTofu preview or plan runs for pull requests from forks", body)
        notice = [job for job in harness.jobs if job[:2] == ("opentofu-preview.yml", "fork-notice")]
        self.assertEqual(notice, [("opentofu-preview.yml", "fork-notice", None, {})])

    def test_a_reopened_fork_pr_updates_the_existing_notice_instead_of_posting_another(self):
        notice = self.preview(head_repository_id=999).log("gh")[0][4].split("=", 1)[1]
        self.assertTrue(notice.startswith("<!-- opentofu-fork-notice -->\n"))
        bot = {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"}
        comments = [
            # Someone quoting the marker is not the notice.
            {"id": 7, "user": USER, "body": notice},
            {"id": 8, "user": bot, "body": notice},
        ]
        writes = self.preview(head_repository_id=999, action="reopened", comments=comments).log("gh")
        self.assertEqual([write[:3] for write in writes],
                         [[f"repos/{REPOSITORY}/issues/comments/8", "--method", "PATCH"]])
        self.assertEqual(writes[0][4].split("=", 1)[1], notice)

    def test_a_reopened_fork_pr_without_a_notice_gets_one(self):
        writes = self.preview(head_repository_id=999, action="reopened").log("gh")
        self.assertEqual([write[:3] for write in writes],
                         [[f"repos/{REPOSITORY}/issues/12/comments", "--method", "POST"]])

    def test_a_fork_pr_is_noted_once_not_on_every_push(self):
        harness = self.preview(head_repository_id=999, action="synchronize")
        self.assertEqual(harness.log("gh"), [])
        self.assertIn(("opentofu-preview.yml", "fork-notice", "skipped", None), harness.jobs)

    def test_a_same_repository_pr_gets_no_fork_notice(self):
        harness = self.preview()
        self.assertIn(("opentofu-preview.yml", "fork-notice", "skipped", None), harness.jobs)


class SampleClientRegistrationTest(SampleClientPullRequest):
    plan_environment = "tofu-plan"
    apply_environment = "tofu-apply"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.client = shutil.copytree(CLIENT, Path(directory.name, "client"))
        config = self.client / "opentofu-client.json"
        settings = json.loads(config.read_text())
        settings["deployment"] = {"default": "manual"}
        settings["stack_defaults"] = {"credential_profile": "widgets"}
        settings["policy_presets"] = {"small": {"scope": {"example_widget": {"size": ["small"]}}}}
        settings["profile_policies"] = {"widgets": "small"}
        settings["credential_profiles"] = {"widgets": {
            "plan_environment": self.plan_environment, "apply_environment": self.apply_environment,
            "inputs": ["TF_VAR_cloudflare_zone_id"],
            "variables": {"EXAMPLE_TOKEN": "CLOUDFLARE_API_TOKEN"},
        }}
        config.write_text(json.dumps(settings))
        super().setUp()

    def edit(self, origin):
        registry = origin / "opentofu-stacks.json"
        stacks = json.loads(registry.read_text())
        stacks["widgets"] = {"root": "stacks/widgets", "state_identity": "widgets"}
        registry.write_text(json.dumps(stacks))
        root = origin / "stacks/widgets"
        root.mkdir()
        (root / "main.tf").write_text(
            'terraform {\n  required_providers {\n    example = { source = "example/example" }\n  }\n}\n'
            'resource "example_widget" "main" {}\n'
        )

    def test_push_only_widget_allows_manual_plan_but_stops_apply_before_credentials(self):
        config = self.origin / "opentofu-client.json"
        settings = json.loads(config.read_text())
        settings["deployment"] = {"default": "automatic", "stacks": {"widgets": "push-only"}}
        config.write_text(json.dumps(settings))
        main = self.harness("workflow_dispatch", self.merge)
        main.client = self.origin
        main.gh_responses = {f"repos/{REPOSITORY}/branches/main": {"commit": {"sha": self.merge}}}
        main.plans["stacks/widgets"] = repositories_plan()
        main.call(CALLERS / "opentofu-plan.yml", "plan", inputs={"stack_id": "widgets"})
        with self.assertRaisesRegex(WorkflowError, "push-only"):
            main.call(CALLERS / "opentofu-apply.yml", "apply", inputs={
                "stack_id": "widgets", "plan_run_id": "7002", "plan_artifact_id": "901",
                "verify_credentials_only": False, "allow_delete": True})
        self.assertNotIn(self.apply_environment, {job[2] for job in main.jobs})

    def test_new_provider_registration_through_reviewed_apply_and_verification(self):
        from html import unescape

        widget = resource("example_widget.main", ["create"], None, {"size": "small"})
        widget["provider_name"] = "registry.opentofu.org/example/example"
        plan = {**repositories_plan(), "resource_changes": [widget]}
        with patch.dict(FIXTURE_PLANS, {"stacks/widgets": lambda: plan}):
            harness = self.preview()
        body = unescape(harness.log("gh")[0][4])
        self.assertEqual({row["zone_id"] for row in harness.log("tofu")
                          if row["stack"].endswith("/widgets") and row["command"] == "plan"}, {ZONE})
        self.assertIn("#### widgets · changes", body)
        self.assertIn('**Create** <code>"example_widget.main"</code>', body)
        self.assertEqual({entry["environment"] for entry in harness.log("op")},
                         {"fixture-plan-environment", harness.environments[self.plan_environment]["vars"]["OP_ENVIRONMENT_ID"]})
        self.assertNotIn(self.apply_environment, {job[2] for job in harness.jobs})

        self.apply_reviewed_widget(harness, body=harness.log("gh")[0][4].split("=", 1)[1])

    def apply_reviewed_widget(self, preview, body):
        from datetime import datetime, timedelta, timezone
        import hashlib

        main = self.harness("workflow_dispatch", self.merge)
        main.github["run_id"] = 7002
        main.client = self.origin
        main.plans = dict(preview.plans)
        drift = resource("example_widget.existing", ["update"], {"count": None}, {"count": 0})
        main.plans["stacks/widgets"] = {**main.plans["stacks/widgets"], "resource_drift": [drift]}
        repo = f"repos/{REPOSITORY}"
        main.gh_responses = {f"{repo}/branches/main": {"commit": {"sha": self.merge}}}
        main.call(CALLERS / "opentofu-plan.yml", "plan", inputs={"stack_id": "widgets"})
        self.assertFalse(any(row["command"] == "apply" for row in main.log("tofu")))
        self.assertIn("Informational drift", (main.root / "summary.md").read_text())

        now = datetime.now(timezone.utc)

        def stamp(minutes):
            return (now - timedelta(minutes=minutes)).isoformat()

        def artifact(run, name, number, age):
            archive = Path(shutil.make_archive(str(main.root / name), "zip", run.artifacts / name))
            main.gh_responses[f"{repo}/actions/artifacts/{number}/zip"] = str(archive)
            return {"id": number, "name": name, "created_at": stamp(age), "expired": False,
                    "expires_at": stamp(-60), "digest": "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest()}

        preview_artifact = artifact(preview, "preview-12-1-widgets", 900, 8)
        saved = artifact(main, "widgets-plan-1", 901, 1)
        saved["workflow_run"] = {"id": 7002, "head_sha": self.merge, "head_branch": "main",
                                 "repository_id": 321, "head_repository_id": 321}
        repository = {"id": 321, "full_name": REPOSITORY}
        plan = {"id": 7002, "workflow_id": 9, "path": ".github/workflows/opentofu-plan.yml",
                "head_branch": "main", "head_sha": self.merge, "event": "workflow_dispatch", "run_attempt": 1,
                "repository": repository, "head_repository": repository, "run_started_at": stamp(2)}
        pull = preview.gh_responses[f"{repo}/pulls/12"]
        pull["head"]["ref"] = "change"
        pull.update(merged=True, merged_by=USER, merged_at=stamp(4))
        main.gh_responses.update({
            f"{repo}/pulls/12": pull,
            f"{repo}/commits/{self.merge}/pulls?per_page=100": [[{"number": 12}]],
            f"{repo}/git/commits/{self.merge}": preview.gh_responses[f"{repo}/git/commits/{self.merge}"],
            f"{repo}/collaborators/example-dev/permission": {"user": USER, "permission": "write"},
            f"{repo}/issues/12/comments": [[{"body": body, "updated_at": stamp(7),
                "user": {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"}}]],
            f"{repo}/actions/workflows/opentofu-preview.yml": {"id": 5, "path": ".github/workflows/opentofu-preview.yml"},
            f"{repo}/actions/runs/7001": {
                "id": 7001, "workflow_id": 5, "path": ".github/workflows/opentofu-preview.yml",
                "event": "pull_request_target", "head_sha": self.head, "head_branch": "change", "pull_requests": [],
                "run_attempt": 1, "repository": repository, "head_repository": repository,
                "status": "completed", "conclusion": "success", "run_started_at": stamp(9), "updated_at": stamp(6)},
            f"{repo}/actions/runs/7001/artifacts?name=preview-12-1-widgets&per_page=100": [{"artifacts": [preview_artifact]}],
            f"{repo}/actions/workflows/opentofu-plan.yml": {"id": 9, "path": plan["path"]},
            f"{repo}/actions/runs/7002": plan,
            f"{repo}/actions/artifacts/901": saved,
            f"{repo}/actions/runs/7002/attempts/1/jobs?per_page=100": [{"jobs": [
                {"name": "Plan widgets", "status": "completed", "conclusion": "success"}]}],
            f"{repo}/actions/workflows/opentofu-plan.yml/runs?branch=main&head_sha={self.merge}&per_page=100":
                [{"workflow_runs": [plan]}],
            f"{repo}/actions/runs/7002/artifacts?per_page=100": [{"artifacts": [saved]}],
        })
        main.github.update(run_id=7003, actor=USER["login"], actor_id=USER["id"], triggering_actor=USER["login"])
        inputs = {
            "stack_id": "widgets", "plan_run_id": "7002", "plan_artifact_id": "901",
            "verify_credentials_only": False, "allow_delete": False}
        with patch.dict(pull, merged_at=stamp(8)), self.assertRaisesRegex(WorkflowError, "before the merge"):
            main.call(CALLERS / "opentofu-apply.yml", "apply", inputs=inputs)
        main.call(CALLERS / "opentofu-apply.yml", "apply", inputs=inputs)
        self.assertEqual([row["command"] for row in main.log("tofu") if row["command"] in ("plan", "apply")],
                         ["plan", "apply", "plan"])
        self.assertEqual([row["zone_id"] for row in main.log("tofu") if row["command"] in ("plan", "apply")],
                         [ZONE, ZONE, ZONE])
        for name in (self.plan_environment, self.apply_environment):
            role = main.environments[name]
            self.assertIn({"environment": role["vars"]["OP_ENVIRONMENT_ID"],
                           "token": role["secrets"]["OP_SERVICE_ACCOUNT_TOKEN"]}, main.log("op"))
        endpoint = main.environments[self.plan_environment]["vars"]
        self.assertEqual({row["state_endpoint"] for row in main.log("tofu") if row["command"] == "plan"},
                         {endpoint.get("B2_STATE_ENDPOINT", endpoint.get("R2_STATE_ENDPOINT"))})
        self.assertIn("The fresh plan requires no apply.", (main.root / "summary.md").read_text())


class IsolatedB2RegistrationTest(SampleClientRegistrationTest):
    plan_environment = "widgets-plan"
    apply_environment = "widgets-apply"

    def harness(self, *args, **kwargs):
        harness = super().harness(*args, **kwargs)
        harness.environments = dict(ENVIRONMENTS)
        for name in (self.plan_environment, self.apply_environment):
            harness.environments[name] = {
                "vars": {"B2_STATE_ENDPOINT": "https://s3.example.com", "B2_STATE_REGION": "us-west-004",
                         "CLOUDFLARE_ZONE_ID": ZONE, "OP_ENVIRONMENT_ID": name, "OPENTOFU_CREDENTIAL_SOURCE": "onepassword-service-account"},
                "secrets": {"OP_SERVICE_ACCOUNT_TOKEN": "fixture-" + name},
            }
        return harness


class SampleClientPolicyFirstTest(SampleClientPullRequest):
    """The PR changes the preview caller, a behaviour input, and the organization stack's configuration together."""

    changes = (".github/workflows/opentofu-preview.yml", f"{ORGANIZATION_ROOT}/organization.tf")

    def test_the_preview_fails_without_planning_and_says_to_land_the_policy_change_first(self):
        with self.assertRaisesRegex(WorkflowError, "land the policy change first"):
            self.preview()

    def test_the_comment_names_both_groups_of_changed_paths(self):
        try:
            self.preview()
        except WorkflowError:
            pass
        harness = self.last_harness
        self.assertEqual(harness.log("op"), [])
        self.assertEqual(harness.log("tofu"), [])
        writes = harness.log("gh")
        self.assertEqual(len(writes), 1)
        body = writes[0][4].split("=", 1)[1]
        self.assertIn("land the policy change first", body)
        self.assertIn("`.github/workflows/opentofu-preview.yml`", body)
        self.assertIn(f"`{ORGANIZATION_ROOT}/organization.tf`", body)


class SampleClientStackTest(unittest.TestCase):
    """Checks of the client's own stack files, carried over from the client repository this platform came from."""

    def test_each_fixture_plan_changes_exactly_the_resources_its_stack_declares(self):
        # The fake tofu returns a fixture plan, so a stack edit must not leave its fixture describing another stack.
        registered = {entry["root"] for entry in json.loads((CLIENT / "opentofu-stacks.json").read_text()).values()}
        self.assertEqual(set(FIXTURE_PLANS), registered)
        for root, plan in FIXTURE_PLANS.items():
            with self.subTest(root):
                declared = {
                    (f"{kind}.{name}", kind)
                    for config in sorted((CLIENT / root).glob("*.tf"))
                    for kind, name in re.findall(r'^resource "([a-z0-9_]+)" "([A-Za-z0-9_-]+)" \{',
                                                 config.read_text(), re.M)
                }
                self.assertTrue(declared)
                planned = {(change["address"], change["type"]) for change in plan()["resource_changes"]
                           if change.get("mode", "managed") == "managed"}
                self.assertEqual(planned, declared)

    def test_the_billing_email_variable_is_sensitive(self):
        versions = (CLIENT / ORGANIZATION_ROOT / "versions.tf").read_text()
        block = re.search(r'variable "billing_email" \{(.*?)\n\}', versions, re.S)
        self.assertIsNotNone(block)
        self.assertRegex(block.group(1), r"\n\s*sensitive\s*=\s*true\n")

    def test_redirect_rules_are_a_constant_so_computed_rule_fields_can_be_told_apart(self):
        # A reference anywhere in the rules makes the plan drop their constant value. The policy then cannot
        # tell provider-computed rule fields such as logging from configured ones, and blocks the apply.
        config = (CLIENT / WEBSITE_ROOT / "redirect.tf").read_text()
        rules = config[config.index("rules = ["):]
        self.assertNotIn("${", rules)
        self.assertNotRegex(rules, r"\b(var|local|data)\.")


class SampleClientCallerTest(unittest.TestCase):
    def test_the_preview_reruns_when_the_code_the_base_or_main_changes(self):
        # `edited` re-previews a PR whose base changed, such as one GitHub retargets to main after its stacked base
        # merges. `select` ignores an edit that changed only the title or body, which no gate reads.
        caller = load((CALLERS / "opentofu-preview.yml").read_text())
        self.assertEqual(caller["on"], {
            "pull_request_target": {"branches": ["main"], "types": ["opened", "reopened", "synchronize", "edited"]},
            "push": {"branches": ["main"]},
        })
        self.assertIn("(`opened`, `reopened`, `synchronize`, `edited`)", (ROOT / "README.md").read_text())

    def test_the_readme_shows_the_sample_clients_plan_caller(self):
        caller = (CALLERS / "opentofu-plan.yml").read_text()
        caller = caller[caller.index("name:"):]
        self.assertIn(f"```yaml\n{caller}```", (ROOT / "README.md").read_text())

    def test_dependabot_bumps_the_pinned_platform_tag_and_the_readme_shows_how(self):
        text = (CLIENT / ".github/dependabot.yml").read_text()
        config = load(text)
        self.assertEqual(config["version"], 2)
        self.assertEqual([(update["package-ecosystem"], update["directory"]) for update in config["updates"]],
                         [("github-actions", "/")])
        self.assertIn(f"```yaml\n{text}```", (ROOT / "README.md").read_text())

    def test_the_example_callers_and_the_readme_pin_one_tag(self):
        pin = r"rm-industries/opentofu-platform/\.github/workflows/opentofu-[a-z]+\.yml@(\S+)"
        tags = {path.name: re.findall(pin, path.read_text()) for path in sorted(CALLERS.glob("opentofu-*.yml"))}
        tags["README.md"] = re.findall(pin, (ROOT / "README.md").read_text())
        self.assertEqual({tag for found in tags.values() for tag in found}, {Harness.DEFAULT_TAG}, tags)
        self.assertTrue(all(tags.values()), tags)

    def test_a_caller_must_pin_the_platform_tag_and_grant_what_the_workflow_needs(self):
        harness = Harness(self, CLIENT, github("workflow_dispatch"), VARIABLES, ENVIRONMENTS, tag="v9.9.9")
        with self.assertRaisesRegex(WorkflowError, "at v9.9.9"):
            harness.call(CALLERS / "opentofu-plan.yml", "plan")
        with tempfile.TemporaryDirectory() as directory:
            caller = Path(directory, "caller.yml")
            caller.write_text((CALLERS / "opentofu-plan.yml").read_text().replace("      id-token: write\n", ""))
            harness.tag = Harness.DEFAULT_TAG
            with self.assertRaisesRegex(WorkflowError, "must grant id-token: write"):
                harness.call(caller, "plan")


class ScheduledDriftTest(SampleClientHarness):
    def report(self, harness):
        caller = harness.root / "caller.yml"
        caller.write_text(f"""jobs:
  report:
    permissions:
      contents: read
      id-token: write
    uses: {PLATFORM_REPOSITORY}/.github/workflows/opentofu-drift.yml@{harness.tag}
""")
        harness.call(caller, "report")

    def test_manual_event_cannot_start_scheduled_planning(self):
        harness = self.harness("workflow_dispatch")
        self.report(harness)
        self.assertFalse(harness.log("tofu"))
        self.assertFalse(harness.log("op"))

    def test_schedule_reports_without_deployment_or_review_evidence(self):
        harness = self.harness("schedule")
        self.report(harness)
        summary = (harness.root / "summary.md").read_text()
        self.assertIn("Clean — `github-repositories`", summary)
        self.assertIn("Changed — `example-website`", summary)
        self.assertNotIn(ACCOUNT_SECRET, summary)
        self.assertNotIn(BILLING_EMAIL, summary)
        self.assertFalse(list(harness.artifacts.glob("*")))
        self.assertNotIn("apply", [entry["command"] for entry in harness.log("tofu")])
        self.assertEqual({entry["token"] for entry in harness.log("op")}, {"fixture-plan-token"})

    def test_failed_plan_identifies_stack_without_private_logs(self):
        harness = self.harness("schedule")
        del harness.plans[ZONE_ROOT]
        with self.assertRaises(WorkflowError):
            self.report(harness)
        summary = (harness.root / "summary.md").read_text()
        self.assertIn("Failed — `example-zone`", summary)
        self.assertNotIn("fake tofu", summary)

    def test_refresh_and_output_changes_are_visible_without_values(self):
        harness = self.harness("schedule")
        harness.plans[REPOSITORIES_ROOT].update(
            resource_drift=[{"address": "github_repository.example", "change": {"actions": ["update"]}}],
            output_changes={"endpoint": {"actions": ["update"], "after": "private-value"}},
        )
        self.report(harness)
        summary = (harness.root / "summary.md").read_text()
        self.assertIn("Changed — `github-repositories`", summary)
        self.assertIn("github&#95;repository.example", summary)
        self.assertIn("root output <code>&quot;endpoint&quot;</code>", summary)
        self.assertNotIn("private-value", summary)


if __name__ == "__main__":
    unittest.main()
