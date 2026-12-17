import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
ZONE_STACK = {
    "root": "stacks/cloudflare/zone/example.com",
    "state_identity": "cloudflare-zone-example-com",
    "credential_profile": "cloudflare-zone",
}
REPOSITORIES_STACK = {
    "root": "stacks/github/repositories",
    "state_identity": "github-repositories",
    "credential_profile": "github-repositories",
}


class StackSelectionTest(unittest.TestCase):
    def select(self, *args, registry, defaults=None):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory, "repository")
            (repository / ".github/ci").mkdir(parents=True)
            for name in ("stacks.py", "credential-profiles.json"):
                shutil.copy(ROOT / ".github/ci" / name, repository / ".github/ci" / name)
            # stacks.py reads the client root through stack_profiles.
            shutil.copytree(ROOT / "scripts", repository / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
            (repository / "opentofu-stacks.json").write_text(json.dumps(registry))
            for entry in registry.values():
                (repository / entry["root"]).mkdir(parents=True, exist_ok=True)
            output = Path(directory, "output")
            env = {**os.environ, "GITHUB_OUTPUT": str(output)}
            if defaults is not None:
                config = repository / "opentofu-client.json"
                config.write_text(json.dumps({"stack_defaults": defaults}))
                env["OPENTOFU_CLIENT_CONFIG"] = str(config)
            result = subprocess.run(
                [sys.executable, repository / ".github/ci/stacks.py", *args],
                cwd=repository, env=env, capture_output=True, text=True,
            )
            outputs = dict(line.split("=", 1) for line in output.read_text().splitlines()) if output.exists() else {}
            return result, outputs

    def test_invalid_default_names_the_setting_to_fix(self):
        result, outputs = self.select(registry={"example": ZONE_STACK}, defaults={"credential_profile": "unknown"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stack_defaults.credential_profile", result.stderr)
        self.assertFalse(outputs)

    def test_selected_and_matrix_operations_share_the_stack_state_lock(self):
        registry = {"example-dns": ZONE_STACK, "github-repositories": REPOSITORIES_STACK}
        result, outputs = self.select(registry=registry)
        self.assertEqual(result.returncode, 0, result.stderr)
        stacks = {item["id"]: item for item in json.loads(outputs["matrix"])["include"]}
        self.assertEqual(stacks["github-repositories"]["state_group"], "opentofu-state-github-repositories")
        stack = stacks["example-dns"]
        self.assertEqual(stack, {
            "id": "example-dns",
            "root": "stacks/cloudflare/zone/example.com",
            "state_identity": "cloudflare-zone-example-com",
            "state_group": "opentofu-state-cloudflare-zone-example-com",
            "credential_profile": "cloudflare-zone",
            "plan_environment": "tofu-plan",
            "apply_environment": "tofu-apply",
        })
        result, outputs = self.select("example-dns", registry=registry)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({key: outputs[key] for key in stack}, stack)

    def test_website_hosting_stack_plans_in_tofu_plan_and_applies_in_tofu_apply(self):
        hosting = {"root": "stacks/cloudflare/pages/example", "state_identity": "website-hosting-example",
                   "credential_profile": "website-hosting"}
        result, outputs = self.select("website", registry={"website": hosting})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((outputs["credential_profile"], outputs["plan_environment"], outputs["apply_environment"]),
                         ("website-hosting", "tofu-plan", "tofu-apply"))

    def test_organization_stack_has_its_own_state_lock_and_the_github_repositories_profile(self):
        organization = {"root": "stacks/github/organization", "state_identity": "github-organization",
                        "credential_profile": "github-repositories"}
        registry = {"github-repositories": REPOSITORIES_STACK, "github-organization": organization}
        result, outputs = self.select("github-organization", registry=registry)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({key: outputs[key] for key in (
            "id", "root", "state_identity", "state_group", "credential_profile", "plan_environment", "apply_environment",
        )}, {
            "id": "github-organization", "root": "stacks/github/organization", "state_identity": "github-organization",
            "state_group": "opentofu-state-github-organization", "credential_profile": "github-repositories",
            "plan_environment": "tofu-plan", "apply_environment": "tofu-apply",
        })

    def test_unknown_stack_fails_without_resolving_credentials_or_a_lock(self):
        result, outputs = self.select("unknown", registry={"example-dns": ZONE_STACK})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(outputs, {})
        self.assertIn("Unknown OpenTofu stack", result.stderr)

    def test_an_empty_registry_selects_no_stacks_without_failing(self):
        result, outputs = self.select(registry={})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(outputs, {"count": "0", "matrix": '{"include": []}'})

    def test_a_registered_matrix_reports_its_stack_count(self):
        result, outputs = self.select(registry={"example-dns": ZONE_STACK, "github-repositories": REPOSITORIES_STACK})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(outputs["count"], "2")

    def test_a_named_stack_cannot_be_selected_from_an_empty_registry(self):
        result, outputs = self.select("example-dns", registry={})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(outputs, {})
        self.assertIn("Unknown OpenTofu stack", result.stderr)

    def test_stack_with_an_undefined_credential_profile_is_rejected(self):
        result, outputs = self.select(registry={"example-dns": {**ZONE_STACK, "credential_profile": "cloudflare-zone-dns"}})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(outputs, {})

    def test_stack_root_outside_the_stacks_directory_is_rejected(self):
        result, outputs = self.select(registry={"example-dns": {**ZONE_STACK, "root": "modules/example"}})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(outputs, {})
