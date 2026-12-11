import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/bootstrap/helper.py"
MANIFEST = str(ROOT / "tests/fixtures/client-manifest.json")
WIZARD = ROOT / "scripts/bootstrap/wizard.sh"
ACCOUNT_ID = "0123456789abcdef0123456789abcdef"
VAULT_ID = "abcdefghijklmnopqrstuvwxyz"


class WizardStateTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state_file = Path(directory.name, "state")

    def state(self, *args):
        return subprocess.run(
            [sys.executable, str(HELPER), "state", "--file", str(self.state_file), *args],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
        )

    def stages_to_run(self, *args):
        result = self.state("plan", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return [int(stage) for stage in result.stdout.split()]

    def test_values_round_trip_in_wizard_env_format(self):
        self.assertEqual(self.state("set", "CLOUDFLARE_ACCOUNT_ID", ACCOUNT_ID).returncode, 0)
        self.assertEqual(self.state("set", "VAULT_ID", VAULT_ID).returncode, 0)
        self.assertEqual(self.state("set", "VAULT_ID", VAULT_ID).returncode, 0)
        self.assertEqual(self.state("get", "VAULT_ID").stdout, VAULT_ID)
        self.assertEqual(
            sorted(self.state_file.read_text().splitlines()),
            [f"CLOUDFLARE_ACCOUNT_ID='{ACCOUNT_ID}'", f"VAULT_ID='{VAULT_ID}'"],
        )
        self.assertEqual(self.state_file.stat().st_mode & 0o777, 0o600)

    def test_write_never_follows_a_planted_temporary_file_link(self):
        victim = Path(self.state_file.parent, "victim")
        victim.write_text("untouched\n")
        Path(f"{self.state_file}.tmp").symlink_to(victim)
        self.assertEqual(self.state("set", "VAULT_ID", VAULT_ID).returncode, 0)
        self.assertEqual(victim.read_text(), "untouched\n")
        self.assertEqual(self.state("get", "VAULT_ID").stdout, VAULT_ID)
        self.assertFalse(self.state_file.is_symlink())

    def test_missing_value_is_reported_as_absent(self):
        result = self.state("get", "VAULT_ID")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")

    def test_refuses_keys_outside_the_non_secret_allowlist(self):
        result = self.state("set", "CLOUDFLARE_API_TOKEN", "tok3n-value-that-must-not-land")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.state_file.exists())
        self.assertNotIn("tok3n-value-that-must-not-land", result.stdout + result.stderr)

    def test_refuses_a_secret_pasted_into_an_identifier_field(self):
        pasted = "v1.0-aBcD3fGh1jKlMn0pQrStUvWxYz0123456789"
        result = self.state("set", "CLOUDFLARE_ACCOUNT_ID", pasted)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.state_file.exists())
        self.assertNotIn(pasted, result.stdout + result.stderr)

    def test_fresh_run_plans_every_stage_in_order(self):
        self.assertEqual(self.stages_to_run(), [1, 2, 3, 4, 5])

    def test_resume_skips_completed_stages(self):
        self.state("done", "1")
        self.state("done", "3")
        self.assertEqual(self.stages_to_run(), [2, 4, 5])

    def test_from_reruns_that_stage_and_everything_after(self):
        for stage in range(1, 6):
            self.state("done", str(stage))
        self.assertEqual(self.stages_to_run(), [])
        self.assertEqual(self.stages_to_run("--from", "4"), [4, 5])

    def test_from_rejects_unknown_stage(self):
        self.assertNotEqual(self.state("plan", "--from", "6").returncode, 0)
        self.assertNotEqual(self.state("done", "0").returncode, 0)

    def test_stage_names_are_listed_in_order(self):
        result = run_helper("stages")
        self.assertEqual(result.returncode, 0, result.stderr)
        names = result.stdout.splitlines()
        self.assertEqual(names, ["R2 state bucket and token", "Cloudflare read and write tokens", "GitHub Apps",
                                 "1Password Environments check", "GitHub environments"])

    def test_status_lists_every_stage(self):
        self.state("done", "2")
        lines = self.state("status").stdout.splitlines()
        self.assertEqual(len(lines), 5)
        self.assertIn("pending", lines[0])
        self.assertIn("done", lines[1])
        self.assertIn("R2", lines[0])
        self.assertIn("GitHub environments", lines[4])


def run_helper(*args, stdin=None):
    return subprocess.run(
        [sys.executable, str(HELPER), *args], capture_output=True, text=True, input=stdin,
        env={**os.environ, "BOOTSTRAP_MANIFEST": MANIFEST},
    )


class RoleNamesTest(unittest.TestCase):
    def test_role_derived_names(self):
        expected = {
            ("plan", "title"): "Plan", ("deploy", "title"): "Deploy",
            ("plan", "upper"): "PLAN", ("deploy", "upper"): "DEPLOY",
            ("plan", "other"): "deploy", ("deploy", "other"): "plan",
            ("plan", "github_environment"): "tofu-plan", ("deploy", "github_environment"): "tofu-apply",
            ("plan", "op_environment_name"): "EX CI - Plan",
            ("deploy", "op_environment_name"): "EX CI - Deploy",
        }
        for (role, field), value in expected.items():
            with self.subTest(role=role, field=field):
                result = run_helper("role", role, field)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, value)

    def test_unknown_role_or_field_is_rejected(self):
        self.assertNotEqual(run_helper("role", "admin", "title").returncode, 0)
        self.assertNotEqual(run_helper("role", "plan", "private_key").returncode, 0)


class VaultItemTitleTest(unittest.TestCase):
    def test_titles_follow_the_vault_naming_convention(self):
        expected = {
            "passphrase": "OpenTofu - EX - State Encryption",
            "cloudflare-read": "Cloudflare - EX - OpenTofu Plan",
            "cloudflare-write": "Cloudflare - EX - OpenTofu Deploy",
            "r2-state": "Cloudflare - EX - OpenTofu State",
            "plan-service-account": "Service Account Auth Token: EX OpenTofu Plan",
            "deploy-service-account": "Service Account Auth Token: EX OpenTofu Deploy",
        }
        for key, title in expected.items():
            with self.subTest(key=key):
                result = run_helper("item-title", key)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, title + "\n")


class VaultFieldLabelTest(unittest.TestCase):
    def test_environment_mapping_reads_the_vault_field_labels(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("bootstrap_helper", HELPER)
        helper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(helper)
        for role in ("plan", "deploy"):
            mapping = helper.environment_mapping(role)
            self.assertEqual(mapping["R2_STATE_ACCESS_KEY_ID"], ("r2-state", "access key"))
            self.assertEqual(mapping["R2_STATE_SECRET_ACCESS_KEY"], ("r2-state", "secret access key"))
            self.assertEqual(mapping["TOFU_STATE_PASSPHRASE"], ("passphrase", "password"))
            self.assertEqual(mapping["CLOUDFLARE_API_TOKEN"][1], "credential")


class PickIdTest(unittest.TestCase):
    def test_prints_the_id_of_the_one_entry_with_that_name(self):
        listing = '[{"id": "a1", "name": "Vault"}, {"id": "b2", "name": "Other"}]'
        result = run_helper("pick-id", "--name", "Vault", stdin=listing)
        self.assertEqual((result.returncode, result.stdout), (0, "a1\n"))

    def test_prints_nothing_when_the_name_is_missing_or_repeated(self):
        for listing in ("", "[]", '[{"id": "a1", "name": "Vault"}, {"id": "b2", "name": "Vault"}]'):
            with self.subTest(listing=listing):
                result = run_helper("pick-id", "--name", "Vault", stdin=listing)
                self.assertEqual((result.returncode, result.stdout), (0, "\n"))


class WizardEntryPointTest(unittest.TestCase):
    def run_wizard(self, *args):
        with tempfile.TemporaryDirectory() as directory:
            return subprocess.run(
                ["bash", str(WIZARD), *args],
                capture_output=True, text=True, stdin=subprocess.DEVNULL,
                env={**os.environ, "WIZARD_STATE_FILE": str(Path(directory, "state"))},
            )

    def test_status_reports_without_prompting(self):
        result = self.run_wizard("--status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 5)

    def test_install_app_stops_when_the_app_id_is_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            gh = Path(directory, "gh")
            gh.write_text("#!/bin/sh\nexit 0\n")
            gh.chmod(0o700)
            result = subprocess.run(
                ["bash", "-c", f'source "{WIZARD}"; install_app plan'],
                capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20,
                env={**os.environ, "PATH": f"{directory}:{os.environ['PATH']}",
                     "WIZARD_STATE_FILE": str(Path(directory, "state"))},
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--stage 3", result.stdout + result.stderr)

    def test_rejects_unknown_stage(self):
        self.assertNotEqual(self.run_wizard("--from", "9").returncode, 0)
        self.assertNotEqual(self.run_wizard("--bogus").returncode, 0)


if __name__ == "__main__":
    unittest.main()
