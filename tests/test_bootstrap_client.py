"""The bootstrap names every client-specific value from its parameters, keeping the vault's naming conventions."""

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/bootstrap/helper.py"
WIZARD = ROOT / "scripts/bootstrap/wizard.sh"
CLIENT = {"BOOTSTRAP_ORGANIZATION": "other-org", "BOOTSTRAP_CODE": "ZZ"}


def run_helper(*args, env=CLIENT):
    result = subprocess.run([sys.executable, str(HELPER), *args], capture_output=True, text=True,
                            stdin=subprocess.DEVNULL, env={**os.environ, **env})
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout


class BootstrapHelperClientTest(unittest.TestCase):
    def test_vault_item_titles_use_the_client_code(self):
        for key, title in {
            "r2-state": "Cloudflare - ZZ - OpenTofu State",
            "cloudflare-read": "Cloudflare - ZZ - OpenTofu Plan",
            "cloudflare-write": "Cloudflare - ZZ - OpenTofu Deploy",
            "plan-app": "GitHub App – ZZ OpenTofu Plan",
            "deploy-app": "GitHub App – ZZ OpenTofu Deploy",
            "passphrase": "OpenTofu — ZZ — State Encryption",
            "plan-service-account": "Service Account Auth Token: ZZ OpenTofu Plan",
        }.items():
            with self.subTest(key):
                self.assertEqual(run_helper("item-title", key), title + "\n")

    def test_roles_use_the_client_code(self):
        self.assertEqual(run_helper("role", "plan", "app_name"), "ZZ OpenTofu Plan")
        self.assertEqual(run_helper("role", "deploy", "op_environment_name"), "ZZ CI - Deploy")

    def test_the_app_manifest_belongs_to_the_client_organization_and_keeps_issues(self):
        manifest = json.loads(run_helper("manifest", "deploy"))
        self.assertEqual(manifest["name"], "ZZ OpenTofu Deploy")
        self.assertIn("other-org", manifest["description"])
        self.assertEqual(manifest["url"], "https://github.com/other-org/infrastructure")
        self.assertEqual(manifest["default_permissions"]["issues"], "write")

    def test_the_defaults_are_neutral(self):
        self.assertEqual(run_helper("role", "plan", "app_name", env={}), "EX OpenTofu Plan")


class WizardClientTest(unittest.TestCase):
    def wizard_values(self, env):
        script = f'source "{WIZARD}"; printf "%s\\n" "$ORG" "$REPO" "$VAULT_NAME" "$BUCKET" "$ZONE"'
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                env={**os.environ, **env})
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def test_the_wizard_takes_the_client_from_its_parameters(self):
        self.assertEqual(self.wizard_values({
            **CLIENT, "BOOTSTRAP_VAULT_NAME": "Other Vault", "BOOTSTRAP_STATE_BUCKET": "other-state",
            "BOOTSTRAP_ZONE": "example.net",
        }), ["other-org", "other-org/infrastructure", "Other Vault", "other-state", "example.net"])

    def test_the_wizard_defaults_derive_from_the_organization(self):
        self.assertEqual(self.wizard_values(CLIENT),
                         ["other-org", "other-org/infrastructure", "other-org", "other-org-opentofu-state",
                          "example.com"])

    def test_without_a_vault_id_the_wizard_stops_before_calling_1password(self):
        script = f'op() {{ echo called-op; }}; source "{WIZARD}"; ensure_vault'
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                                env={**os.environ, **CLIENT, "WIZARD_STATE_FILE": "/nonexistent/state"})
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("called-op", result.stdout)
        self.assertIn("BOOTSTRAP_VAULT_ID", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
