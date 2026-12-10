"""The bootstrap reads every client name from the client manifest; none is hard-coded."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/bootstrap/helper.py"
WIZARD = ROOT / "scripts/bootstrap/wizard.sh"
OTHER_CLIENT = {
    "code": "ZZ",
    "display_name": "Other Client",
    "organization": "other-org",
    "domain": "example.net",
    "email_on_domain": False,
    "authorization": "missing",
}


def write_manifest(test, manifest):
    directory = tempfile.TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    path = Path(directory.name, "client.json")
    path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return str(path)


def run_helper(*args, manifest=None):
    env = {key: value for key, value in os.environ.items() if not key.startswith("BOOTSTRAP_")}
    if manifest:
        env["BOOTSTRAP_MANIFEST"] = manifest
    return subprocess.run([sys.executable, str(HELPER), *args], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, env=env)


def helper_output(*args, manifest=None):
    result = run_helper(*args, manifest=manifest)
    if result.returncode:
        raise AssertionError(result.stderr)
    return result.stdout


class BootstrapHelperClientTest(unittest.TestCase):
    def setUp(self):
        self.manifest = write_manifest(self, OTHER_CLIENT)

    def test_vault_item_titles_come_from_the_manifest(self):
        for key, title in {
            "r2-state": "Cloudflare - ZZ - OpenTofu State",
            "cloudflare-read": "Cloudflare - ZZ - OpenTofu Plan",
            "cloudflare-write": "Cloudflare - ZZ - OpenTofu Deploy",
            "plan-app": "GitHub App - ZZ OpenTofu Plan",
            "deploy-app": "GitHub App - ZZ OpenTofu Deploy",
            "passphrase": "OpenTofu - ZZ - State Encryption",
            "plan-service-account": "Service Account Auth Token: ZZ OpenTofu Plan",
            "deploy-service-account": "Service Account Auth Token: ZZ OpenTofu Deploy",
        }.items():
            with self.subTest(key):
                self.assertEqual(helper_output("item-title", key, manifest=self.manifest), title + "\n")

    def test_role_names_come_from_the_manifest(self):
        self.assertEqual(helper_output("role", "plan", "app_name", manifest=self.manifest), "ZZ OpenTofu Plan")
        self.assertEqual(helper_output("role", "deploy", "op_environment_name", manifest=self.manifest),
                         "ZZ CI - Deploy")
        self.assertEqual(helper_output("role", "deploy", "service_account", manifest=self.manifest),
                         "ZZ OpenTofu Deploy")

    def test_the_app_manifest_belongs_to_the_client_organization(self):
        manifest = json.loads(helper_output("manifest", "deploy", manifest=self.manifest))
        self.assertEqual(manifest["name"], "ZZ OpenTofu Deploy")
        self.assertIn("other-org", manifest["description"])
        self.assertEqual(manifest["url"], "https://github.com/other-org/infrastructure")

    def test_the_app_manifests_include_issues(self):
        plan = json.loads(helper_output("manifest", "plan", manifest=self.manifest))
        deploy = json.loads(helper_output("manifest", "deploy", manifest=self.manifest))
        self.assertEqual(plan["default_permissions"]["issues"], "read")
        self.assertEqual(deploy["default_permissions"]["issues"], "write")

    def test_overridden_names_flow_through(self):
        manifest = write_manifest(self, {**OTHER_CLIENT, "github_apps": {"plan": "ZZ Infra Plan"},
                                         "onepassword": {"environments": {"plan": "ZZ CI - Preview"}}})
        self.assertEqual(json.loads(helper_output("manifest", "plan", manifest=manifest))["name"], "ZZ Infra Plan")
        self.assertEqual(helper_output("item-title", "plan-app", manifest=manifest), "GitHub App - ZZ Infra Plan\n")
        self.assertEqual(helper_output("role", "plan", "op_environment_name", manifest=manifest), "ZZ CI - Preview")

    def test_the_app_manifest_points_at_the_manifests_repository(self):
        manifest = write_manifest(self, {**OTHER_CLIENT, "infrastructure_repository": "platform-config"})
        app = json.loads(helper_output("manifest", "plan", manifest=manifest))
        self.assertEqual(app["url"], "https://github.com/other-org/platform-config")
        self.assertEqual(app["redirect_url"], "https://github.com/other-org/platform-config")

    def test_name_prints_a_resolved_manifest_value(self):
        self.assertEqual(helper_output("name", "state_bucket", manifest=self.manifest), "other-org-opentofu-state\n")
        self.assertEqual(helper_output("name", "onepassword.vault", manifest=self.manifest), "Other Client\n")
        # An optional value that isn't set prints as empty.
        self.assertEqual(helper_output("name", "zone_id", manifest=self.manifest), "\n")

    def test_the_manifest_can_be_passed_as_an_option(self):
        self.assertEqual(helper_output("--manifest", self.manifest, "role", "plan", "app_name"), "ZZ OpenTofu Plan")

    def test_names_need_a_manifest(self):
        result = run_helper("item-title", "r2-state")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("BOOTSTRAP_MANIFEST", result.stderr)

    def test_commands_without_names_need_no_manifest(self):
        self.assertEqual(len(helper_output("stages").splitlines()), 6)

    def test_an_unconventional_manifest_is_refused_with_every_problem(self):
        manifest = write_manifest(self, {**OTHER_CLIENT, "onepassword": {"items": {
            "passphrase": "OpenTofu \u2014 ZZ \u2014 State Encryption", "plan-app": "GitHub App \u2013 ZZ OpenTofu Plan"}}})
        result = run_helper("item-title", "r2-state", manifest=manifest)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("onepassword.items.passphrase", result.stderr)
        self.assertIn("onepassword.items.plan-app", result.stderr)

    def test_an_invalid_manifest_is_refused(self):
        manifest = write_manifest(self, {key: value for key, value in OTHER_CLIENT.items() if key != "domain"})
        result = run_helper("item-title", "r2-state", manifest=manifest)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("domain: required", result.stderr)


FAKE_OP = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_OP_LOG"], "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "stdin": sys.stdin.read()}) + "\\n")
"""


class StoreItemCategoryTest(unittest.TestCase):
    """Each vault item is created with the 1Password category the manifest resolves for it."""

    def store(self, key, values):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        fake = Path(directory.name, "op")
        fake.write_text(FAKE_OP)
        fake.chmod(0o755)
        log = Path(directory.name, "op.log")
        env = {name: value for name, value in os.environ.items() if not name.startswith("BOOTSTRAP_")}
        env.update(BOOTSTRAP_MANIFEST=write_manifest(self, OTHER_CLIENT), FAKE_OP_LOG=str(log),
                   PATH=f"{directory.name}:{os.environ['PATH']}")
        result = subprocess.run([sys.executable, str(HELPER), "store-item", key, "--vault-id", "vault123"],
                                input="\0".join(values), capture_output=True, text=True, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(len(calls), 1)
        return json.loads(calls[0]["stdin"])

    def test_cloudflare_credentials_are_api_credentials(self):
        self.assertEqual(self.store("r2-state", ["key-id", "key-secret"])["category"], "API_CREDENTIAL")
        self.assertEqual(self.store("cloudflare-read", ["token"])["category"], "API_CREDENTIAL")
        self.assertEqual(self.store("cloudflare-write", ["token"])["category"], "API_CREDENTIAL")

    def test_service_account_tokens_are_api_credentials(self):
        item = self.store("deploy-service-account", ["token"])
        self.assertEqual((item["title"], item["category"]),
                         ("Service Account Auth Token: ZZ OpenTofu Deploy", "API_CREDENTIAL"))

    def test_item_category_prints_the_resolved_category(self):
        manifest = write_manifest(self, OTHER_CLIENT)
        self.assertEqual(helper_output("item-category", "passphrase", manifest=manifest), "PASSWORD\n")
        self.assertEqual(helper_output("item-category", "plan-app", manifest=manifest), "SECURE_NOTE\n")


def run_bash(script, manifest=None, **env):
    base = {key: value for key, value in os.environ.items() if not key.startswith("BOOTSTRAP_")}
    if manifest:
        base["BOOTSTRAP_MANIFEST"] = manifest
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          env={**base, **env}, timeout=30)


class WizardClientTest(unittest.TestCase):
    def test_the_wizard_takes_every_name_from_the_manifest(self):
        manifest = write_manifest(self, {**OTHER_CLIENT, "state_bucket": "other-state",
                                         "onepassword": {"vault": "Other Vault"}})
        result = run_bash(f'source "{WIZARD}"; load_manifest; '
                          'printf "%s\\n" "$ORG" "$REPO" "$VAULT_NAME" "$BUCKET" "$ZONE" "$CODE"', manifest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(),
                         ["other-org", "other-org/infrastructure", "Other Vault", "other-state", "example.net", "ZZ"])

    def test_the_wizard_takes_the_repository_and_token_names_from_the_manifest(self):
        manifest = write_manifest(self, {**OTHER_CLIENT, "infrastructure_repository": "platform-config",
                                         "cloudflare_tokens": {"state": "ZZ bucket token", "read": "ZZ reader",
                                                               "write": "ZZ writer"}})
        result = run_bash(f'bash "{WIZARD}" --manifest "{manifest}" --dry-run')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Token name: ZZ bucket token.", result.stdout)
        self.assertIn("Name it ZZ reader.", result.stdout)
        self.assertIn("Name it ZZ writer.", result.stdout)
        self.assertIn("other-org/platform-config", result.stdout)
        self.assertNotIn("other-org/infrastructure", result.stdout)

    def test_the_wizard_takes_the_manifest_as_an_option(self):
        manifest = write_manifest(self, OTHER_CLIENT)
        result = run_bash(f'bash "{WIZARD}" --manifest "{manifest}" --dry-run --stage 1')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("other-org-opentofu-state", result.stdout)

    def test_the_wizard_needs_a_manifest(self):
        result = run_bash(f'bash "{WIZARD}" --dry-run')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--manifest", result.stdout + result.stderr)

    def test_the_wizard_refuses_an_unconventional_manifest(self):
        manifest = write_manifest(self, {**OTHER_CLIENT, "onepassword": {"items": {
            "passphrase": "OpenTofu \u2014 ZZ \u2014 State Encryption"}}})
        result = run_bash(f'bash "{WIZARD}" --manifest "{manifest}" --dry-run')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("onepassword.items.passphrase", result.stdout + result.stderr)

    def test_without_a_vault_id_the_wizard_stops_before_calling_1password(self):
        manifest = write_manifest(self, OTHER_CLIENT)
        result = run_bash(f'op() {{ echo called-op; }}; source "{WIZARD}"; load_manifest; ensure_vault', manifest,
                          WIZARD_STATE_FILE="/nonexistent/state")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("called-op", result.stdout)
        self.assertIn("BOOTSTRAP_VAULT_ID", result.stdout + result.stderr)


class WizardPassphraseTest(unittest.TestCase):
    def test_the_passphrase_is_generated_with_the_manifests_category(self):
        manifest = write_manifest(self, OTHER_CLIENT)
        script = (f'source "{WIZARD}"; load_manifest; ensure_vault() {{ :; }}; st_get() {{ printf vault123; }}; '
                  'item_exists() { [[ $1 != passphrase || -n "${created:-}" ]]; }; ref() { :; }; pause() { :; }; '
                  'op() { if [[ "$1 $2" == "item create" ]]; then created=1; printf "%s\\n" "$@" >&2; fi; }; '
                  'stage_4')
        result = run_bash(script, manifest)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        arguments = result.stderr.splitlines()
        self.assertIn("--category", arguments)
        self.assertEqual(arguments[arguments.index("--category") + 1], "password")
        self.assertIn("OpenTofu - ZZ - State Encryption", arguments)


class NoHardCodedNamesTest(unittest.TestCase):
    """Every naming default lives in scripts/client_manifest.py; the bootstrap only reads the manifest."""

    PATTERNS = (
        r"OpenTofu (Plan|Deploy|State)", r"CI - ", "GitHub App -", "Service Account Auth Token",
        r"Cloudflare - ", "State Encryption", "example-org", r"\bEX\b", r"BOOTSTRAP_(ORGANIZATION|CODE|VAULT_NAME)",
        r"opentofu-state", r"OpenTofu (state|read|write)", r"/infrastructure\b", r"(?i)category[ =]+[\"']?(password|api_credential|secure_note)",
    )

    def test_the_bootstrap_has_no_vault_environment_item_or_app_names(self):
        for path in (HELPER, WIZARD):
            text = path.read_text(encoding="utf-8")
            for pattern in self.PATTERNS:
                with self.subTest(path=path.name, pattern=pattern):
                    self.assertIsNone(re.search(pattern, text))


if __name__ == "__main__":
    unittest.main()
