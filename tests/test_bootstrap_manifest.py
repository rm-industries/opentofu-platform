import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/bootstrap/helper.py"
MANIFEST = str(ROOT / "tests/fixtures/client-manifest.json")
ORG = "example-org"

SHARED_SET = (
    "administration actions actions_variables secrets environments repository_hooks "
    "issues pages repository_custom_properties organization_administration members "
    "organization_actions_variables organization_secrets organization_hooks "
    "organization_custom_roles"
).split()


def run_helper(*args, stdin=None, env=None):
    return subprocess.run(
        [sys.executable, str(HELPER), *args],
        input=stdin, capture_output=True, text=True, env={**os.environ, "BOOTSTRAP_MANIFEST": MANIFEST, **(env or {})},
    )


def manifest(role):
    result = run_helper("manifest", role)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


class ManifestTest(unittest.TestCase):
    def test_plan_app_is_read_only_except_contents(self):
        plan = manifest("plan")
        self.assertEqual(plan["name"], "EX OpenTofu Plan")
        expected = {key: "read" for key in SHARED_SET}
        expected.update(contents="write", metadata="read")
        self.assertEqual(plan["default_permissions"], expected)

    def test_deploy_app_writes_the_same_set(self):
        deploy = manifest("deploy")
        self.assertEqual(deploy["name"], "EX OpenTofu Deploy")
        expected = {key: "write" for key in SHARED_SET}
        expected.update(contents="write", metadata="read", workflows="write")
        self.assertEqual(deploy["default_permissions"], expected)

    def test_both_apps_are_private_without_webhooks(self):
        for role in ("plan", "deploy"):
            app = manifest(role)
            self.assertIs(app["public"], False)
            self.assertIs(app["hook_attributes"]["active"], False)
            self.assertEqual(app["default_events"], [])
            self.assertLessEqual(len(app["name"]), 34)
            self.assertTrue(app["url"].startswith("https://"))
            self.assertTrue(app["redirect_url"].startswith("https://github.com/"))

    def test_manifest_uses_only_documented_permission_levels(self):
        # Levels documented by GitHub for each GitHub App permission key.
        documented = {
            "actions": {"read", "write"}, "administration": {"read", "write"},
            "actions_variables": {"read", "write"}, "contents": {"read", "write"},
            "environments": {"read", "write"}, "issues": {"read", "write"}, "metadata": {"read"},
            "pages": {"read", "write"}, "repository_custom_properties": {"read", "write"},
            "repository_hooks": {"read", "write"}, "secrets": {"read", "write"},
            "workflows": {"write"}, "members": {"read", "write"},
            "organization_actions_variables": {"read", "write"},
            "organization_administration": {"read", "write"},
            "organization_custom_roles": {"read", "write"},
            "organization_hooks": {"read", "write"}, "organization_secrets": {"read", "write"},
        }
        allowed_keys = {
            "name", "url", "hook_attributes", "redirect_url", "callback_urls", "setup_url",
            "description", "public", "default_events", "default_permissions",
            "request_oauth_on_install", "setup_on_update",
        }
        for role in ("plan", "deploy"):
            app = manifest(role)
            self.assertLessEqual(set(app), allowed_keys)
            for key, level in app["default_permissions"].items():
                self.assertIn(level, documented[key], f"{role}: {key}={level}")

    def test_form_posts_manifest_to_organization_creation_page(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory, "plan.html")
            result = run_helper("manifest-form", "plan", "--state", "abc123", "--output", str(output))
            self.assertEqual(result.returncode, 0, result.stderr)
            html = output.read_text()
        self.assertIn(
            f'action="https://github.com/organizations/{ORG}/settings/apps/new?state=abc123"', html
        )
        self.assertIn('method="post"', html)
        self.assertIn('name="manifest"', html)
        self.assertIn("EX OpenTofu Plan", html)

    def test_unknown_role_is_rejected(self):
        self.assertNotEqual(run_helper("manifest", "admin").returncode, 0)


if __name__ == "__main__":
    unittest.main()
