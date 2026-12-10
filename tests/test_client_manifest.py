"""The client manifest: one JSON file decides every name a client uses."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import client_manifest  # noqa: E402

FIXTURE = ROOT / "tests/fixtures/client-manifest.json"


def complete():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def minimal():
    return {
        "code": "EX",
        "display_name": "Example Client",
        "organization": "example-org",
        "domain": "example.com",
        "email_on_domain": False,
        "authorization": "missing",
    }


class ValidateTest(unittest.TestCase):
    def test_a_complete_manifest_is_valid(self):
        self.assertEqual(client_manifest.validate(complete()), [])

    def test_a_manifest_with_the_agreement_missing_is_valid(self):
        manifest = complete()
        manifest["authorization"] = "missing"
        self.assertEqual(client_manifest.validate(manifest), [])

    def test_each_missing_required_field_is_reported(self):
        for field in ("code", "display_name", "organization", "domain", "email_on_domain", "authorization"):
            with self.subTest(field):
                manifest = complete()
                del manifest[field]
                self.assertEqual(client_manifest.validate(manifest), [f"{field}: required"])

    def test_every_problem_is_reported_at_once(self):
        manifest = complete()
        del manifest["code"]
        del manifest["domain"]
        manifest["state_bucket"] = "Not_A_Bucket"
        self.assertEqual(client_manifest.validate(manifest), [
            "code: required",
            "domain: required",
            "state_bucket: must be an R2 bucket name (3 to 63 of a-z, 0-9 and -)",
        ])

    def test_an_authorization_record_needs_every_field(self):
        manifest = complete()
        del manifest["authorization"]["agreement_link"]
        manifest["authorization"]["date"] = "15/01/2026"
        self.assertEqual(client_manifest.validate(manifest), [
            "authorization.agreement_link: required",
            "authorization.date: must be a date, YYYY-MM-DD",
        ])

    def test_authorization_is_a_record_or_the_word_missing(self):
        manifest = complete()
        manifest["authorization"] = "pending"
        self.assertEqual(len(client_manifest.validate(manifest)), 1)
        self.assertIn('"missing"', client_manifest.validate(manifest)[0])

    def test_malformed_values_are_rejected(self):
        for field, value in {
            "code": "ex", "organization": "-example", "domain": "Example.COM", "zone_id": "123",
            "email_on_domain": "no", "pages_project": "Example Org", "display_name": " ",
        }.items():
            with self.subTest(field):
                manifest = complete()
                manifest[field] = value
                errors = client_manifest.validate(manifest)
                self.assertEqual(len(errors), 1, errors)
                self.assertTrue(errors[0].startswith(f"{field}: "), errors)

    def test_unknown_fields_are_rejected(self):
        manifest = complete()
        manifest["vault"] = "Example Client"
        manifest["onepassword"]["items"]["cloudflare-admin"] = "Cloudflare - EX - Admin"
        self.assertEqual(client_manifest.validate(manifest), [
            "vault: unknown field", "onepassword.items.cloudflare-admin: unknown item",
        ])

    def test_an_app_name_over_githubs_limit_is_rejected(self):
        manifest = minimal()
        manifest["github_apps"] = {"deploy": "Example Client Infrastructure Deploy"}
        self.assertEqual(client_manifest.validate(manifest), [
            "github_apps.deploy: 'Example Client Infrastructure Deploy' is longer than GitHub's 34-character limit",
        ])

    def test_two_items_cannot_share_a_title(self):
        manifest = minimal()
        manifest["onepassword"] = {"items": {"cloudflare-write": "Cloudflare - EX - OpenTofu Plan"}}
        self.assertEqual(client_manifest.validate(manifest), [
            "onepassword.items: cloudflare-read, cloudflare-write share the title 'Cloudflare - EX - OpenTofu Plan'",
        ])


class ResolveTest(unittest.TestCase):
    def test_every_name_defaults_from_the_conventions(self):
        expected = complete()
        expected["authorization"] = "missing"
        expected["zone_id"] = None
        expected["quicken_customer"] = None
        self.assertEqual(client_manifest.resolve(minimal()), expected)

    def test_any_name_can_be_overridden(self):
        manifest = minimal()
        manifest.update({
            "state_bucket": "example-state", "pages_project": "example-site",
            "github_apps": {"plan": "EX Infra Plan"},
            "onepassword": {"vault": "Example Vault", "environments": {"deploy": "EX CI - Apply"}},
        })
        resolved = client_manifest.resolve(manifest)
        self.assertEqual(resolved["state_bucket"], "example-state")
        self.assertEqual(resolved["pages_project"], "example-site")
        self.assertEqual(resolved["onepassword"]["vault"], "Example Vault")
        self.assertEqual(resolved["onepassword"]["environments"], {"plan": "EX CI - Plan", "deploy": "EX CI - Apply"})
        self.assertEqual(resolved["github_apps"], {"plan": "EX Infra Plan", "deploy": "EX OpenTofu Deploy"})
        # Item titles that embed an App name follow its override.
        self.assertEqual(resolved["onepassword"]["items"]["plan-app"], "GitHub App – EX Infra Plan")

    def test_an_invalid_manifest_does_not_resolve(self):
        manifest = minimal()
        del manifest["code"]
        with self.assertRaisesRegex(client_manifest.ManifestError, "code: required"):
            client_manifest.resolve(manifest)


def run_cli(*args):
    return subprocess.run([sys.executable, str(ROOT / "scripts/client_manifest.py"), *args],
                          capture_output=True, text=True, stdin=subprocess.DEVNULL)


class CommandLineTest(unittest.TestCase):
    def write(self, manifest):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name, "client.json")
        path.write_text(json.dumps(manifest), encoding="utf-8")
        return str(path)

    def test_validate_prints_every_error_and_fails(self):
        manifest = minimal()
        del manifest["code"]
        del manifest["domain"]
        result = run_cli("validate", self.write(manifest))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.splitlines(), ["code: required", "domain: required"])

    def test_validate_passes_the_fixture(self):
        result = run_cli("validate", str(FIXTURE))
        self.assertEqual((result.returncode, result.stdout), (0, ""))

    def test_get_prints_one_resolved_name(self):
        result = run_cli("get", self.write(minimal()), "onepassword.items.passphrase")
        self.assertEqual(result.stdout, "OpenTofu — EX — State Encryption\n")

    def test_an_unreadable_manifest_fails_cleanly(self):
        result = run_cli("resolve", "/nonexistent/client.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Can't read the client manifest", result.stderr)


if __name__ == "__main__":
    unittest.main()
