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

    def test_control_characters_are_rejected_in_every_text_field(self):
        paths = (
            ("display_name",), ("quicken_customer",), ("authorization", "approver"), ("authorization", "scope"),
            ("onepassword", "vault"), ("onepassword", "environments", "plan"),
            ("onepassword", "service_accounts", "deploy"), ("onepassword", "items", "passphrase"),
            ("github_apps", "plan"), ("cloudflare_tokens", "read"),
        )
        for path in paths:
            for character in ("\x00", "\n", "\t", "\x1b", "\x1f", "\x7f"):
                with self.subTest(path=path, character=repr(character)):
                    manifest = complete()
                    parent = manifest
                    for key in path[:-1]:
                        parent = parent[key]
                    parent[path[-1]] = f"Example{character}Client"
                    self.assertEqual(client_manifest.validate(manifest), [
                        f"{'.'.join(path)}: must not contain control characters",
                    ])

    def test_the_infrastructure_repository_must_be_a_github_repository_name(self):
        for value in ("", "..", "infra structure", "infra/structure", "x" * 101, 7):
            with self.subTest(value=value):
                manifest = complete()
                manifest["infrastructure_repository"] = value
                self.assertEqual(client_manifest.validate(manifest), [
                    "infrastructure_repository: must be a GitHub repository name (1 to 100 of A-Z, a-z, 0-9, ., _ and -)",
                ])

    def test_a_non_production_website_needs_one_host_label_its_own_project_and_environment(self):
        for staging, error in (
            ("dev", "website_staging: must be an object"),
            ({}, "website_staging.host: required"),
            ({"host": "dev", "ref": "dev"}, "website_staging.ref: unknown field"),
            ({"host": "dev.example.com"}, "website_staging.host: must be one DNS label other than www, such as dev"),
            ({"host": "www"}, "website_staging.host: must be one DNS label other than www, such as dev"),
            ({"host": "dev", "pages_project": "Dev Site"},
             "website_staging.pages_project: must be a Cloudflare Pages project name (1 to 58 of a-z, 0-9 and -)"),
            ({"host": "dev", "pages_project": "example-org"},
             "website_staging.pages_project: must differ from pages_project"),
            ({"host": "dev", "environment": "production"},
             "website_staging.environment: must be a GitHub environment name other than production"),
            ({"host": "dev", "environment": ""},
             "website_staging.environment: must be a GitHub environment name other than production"),
            ({"host": "dev", "branch": "main"}, "website_staging.branch: must be a Git branch name other than main"),
            ({"host": "dev", "branch": "a..b"}, "website_staging.branch: must be a Git branch name other than main"),
            ({"host": "dev", "branch": "-dev"}, "website_staging.branch: must be a Git branch name other than main"),
        ):
            with self.subTest(staging=staging):
                self.assertEqual(client_manifest.validate({**minimal(), "website_staging": staging}), [error])
        long = {**minimal(), "pages_project": "p" * 55, "website_staging": {"host": "dev"}}
        self.assertEqual(client_manifest.validate(long), [
            f"website_staging.pages_project: the default {'p' * 55 + '-dev'!r} is longer than a Cloudflare Pages "
            "project name may be; set one",
        ])

    def test_the_website_deploy_token_defaults_to_the_organization(self):
        self.assertEqual(client_manifest.resolve(minimal())["cloudflare_tokens"]["website"],
                         "example-org website Pages deploy")

    def test_cloudflare_tokens_name_state_read_write_and_website(self):
        manifest = complete()
        manifest["cloudflare_tokens"] = {"admin": "EX OpenTofu admin", "read": ""}
        self.assertEqual(client_manifest.validate(manifest), [
            "cloudflare_tokens.admin: unknown field", "cloudflare_tokens.read: must be a non-empty name",
        ])

    def test_an_item_category_must_be_a_1password_category(self):
        manifest = complete()
        manifest["onepassword"]["item_categories"]["passphrase"] = "Password"
        manifest["onepassword"]["item_categories"]["cloudflare-admin"] = "API_CREDENTIAL"
        self.assertEqual(client_manifest.validate(manifest), [
            "onepassword.item_categories.cloudflare-admin: unknown item",
            "onepassword.item_categories.passphrase: must be a 1Password item category, such as API_CREDENTIAL",
        ])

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
        expected["website_staging"] = None
        self.assertEqual(client_manifest.resolve(minimal()), expected)

    def test_a_non_production_website_defaults_its_project_and_environment_from_its_host(self):
        manifest = {**minimal(), "pages_project": "example-site", "website_staging": {"host": "dev"}}
        resolved = client_manifest.resolve(manifest)
        self.assertEqual(resolved["website_staging"],
                         {"host": "dev", "pages_project": "example-site-dev", "environment": "dev", "branch": "dev"})
        self.assertEqual(client_manifest.resolve(resolved), resolved)
        manifest["website_staging"] = {"host": "preview", "pages_project": "example-preview",
                                       "environment": "staging", "branch": "release/next"}
        self.assertEqual(client_manifest.resolve(manifest)["website_staging"], manifest["website_staging"])

    def test_any_name_can_be_overridden(self):
        manifest = minimal()
        manifest.update({
            "state_bucket": "example-state", "pages_project": "example-site",
            "infrastructure_repository": "platform-config", "cloudflare_tokens": {"read": "EX planning token"},
            "github_apps": {"plan": "EX Infra Plan"},
            "onepassword": {"vault": "Example Vault", "environments": {"deploy": "EX CI - Apply"}},
        })
        resolved = client_manifest.resolve(manifest)
        self.assertEqual(resolved["state_bucket"], "example-state")
        self.assertEqual(resolved["pages_project"], "example-site")
        self.assertEqual(resolved["infrastructure_repository"], "platform-config")
        self.assertEqual(resolved["cloudflare_tokens"],
                         {"state": "EX OpenTofu state", "read": "EX planning token", "write": "EX OpenTofu write",
                          "website": "example-org website Pages deploy"})
        self.assertEqual(resolved["onepassword"]["vault"], "Example Vault")
        self.assertEqual(resolved["onepassword"]["environments"], {"plan": "EX CI - Plan", "deploy": "EX CI - Apply"})
        self.assertEqual(resolved["github_apps"], {"plan": "EX Infra Plan", "deploy": "EX OpenTofu Deploy"})
        # Item titles that embed an App name follow its override.
        self.assertEqual(resolved["onepassword"]["items"]["plan-app"], "GitHub App - EX Infra Plan")

    def test_a_resolved_manifest_before_the_domain_is_bought_loads(self):
        # resolve writes null for the zone (and an unset Quicken customer) until the domain is bought.
        resolved = client_manifest.resolve(minimal())
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name, "ex.resolved.json")
        path.write_text(json.dumps(resolved), encoding="utf-8")
        self.assertEqual(client_manifest.load(str(path)), resolved)
        self.assertIsNone(client_manifest.load(str(path))["zone_id"])

    def test_a_null_zone_is_valid_but_a_malformed_one_is_not(self):
        manifest = minimal()
        manifest["zone_id"] = None
        self.assertEqual(client_manifest.validate(manifest), [])
        manifest["zone_id"] = ""
        self.assertEqual(client_manifest.validate(manifest),
                         ["zone_id: must be a Cloudflare zone ID (32 hex characters)"])

    def test_zone_id_names_the_missing_zone(self):
        self.assertEqual(client_manifest.zone_id(client_manifest.resolve(complete())),
                         "fedcba9876543210fedcba9876543210")
        with self.assertRaisesRegex(client_manifest.ManifestError, "no zone_id for example.com"):
            client_manifest.zone_id(client_manifest.resolve(minimal()))

    def test_an_invalid_manifest_does_not_resolve(self):
        manifest = minimal()
        del manifest["code"]
        with self.assertRaisesRegex(client_manifest.ManifestError, "code: required"):
            client_manifest.resolve(manifest)


# Characters that look like a dash. Names and titles allow only the ASCII hyphen-minus, and only as ' - '.
LOOK_ALIKES = {
    "U+2010 hyphen": "\u2010", "U+2011 non-breaking hyphen": "\u2011", "U+2012 figure dash": "\u2012",
    "U+2013 en dash": "\u2013", "U+2014 em dash": "\u2014", "U+2015 horizontal bar": "\u2015",
    "U+2212 minus sign": "\u2212", "U+FE58 small em dash": "\ufe58", "U+FE63 small hyphen-minus": "\ufe63",
    "U+FF0D fullwidth hyphen-minus": "\uff0d", "U+2E3A two-em dash": "\u2e3a", "U+2E3B three-em dash": "\u2e3b",
    "U+058A Armenian hyphen": "\u058a", "U+2043 hyphen bullet": "\u2043", "U+02D7 modifier minus": "\u02d7",
    "U+00AD soft hyphen": "\u00ad", "U+30A0 katakana double hyphen": "\u30a0",
}


def with_environment(**environments):
    manifest = minimal()
    manifest["onepassword"] = {"environments": environments}
    return client_manifest.check_names(client_manifest.resolve(manifest))


def with_items(**titles):
    manifest = minimal()
    manifest["onepassword"] = {"items": {key.replace("_", "-"): title for key, title in titles.items()}}
    return client_manifest.resolve(manifest)


class NamingCheckTest(unittest.TestCase):
    def test_conventional_names_pass(self):
        self.assertEqual(client_manifest.check_names(client_manifest.resolve(complete())), [])

    def test_conventional_overrides_pass(self):
        manifest = minimal()
        manifest["github_apps"] = {"plan": "EX Infra Plan"}
        manifest["onepassword"] = {"items": {"r2-state": "Cloudflare - EX - State Bucket"}}
        self.assertEqual(client_manifest.check_names(client_manifest.resolve(manifest)), [])

    def test_a_machine_credential_title_needs_hyphens(self):
        for title in ("Cloudflare \u2014 EX \u2014 OpenTofu Plan", "Cloudflare \u2013 EX \u2013 OpenTofu Plan",
                      "Cloudflare EX OpenTofu Plan", "Cloudflare - OTHER - OpenTofu Plan"):
            with self.subTest(title):
                self.assertEqual(client_manifest.check_names(with_items(cloudflare_read=title)), [
                    f"onepassword.items.cloudflare-read: {title!r} must be '<Subject> - EX - <Purpose>', "
                    "with ASCII hyphens only",
                ])

    def test_a_machine_credential_title_rejects_every_look_alike_dash(self):
        for name, dash in LOOK_ALIKES.items():
            for title in (f"Cloudflare {dash} EX {dash} OpenTofu Plan", f"Cloudflare - EX - OpenTofu{dash}Plan",
                          f"Cloud{dash}flare - EX - OpenTofu Plan"):
                with self.subTest(dash=name, title=title):
                    self.assertEqual(client_manifest.check_names(with_items(cloudflare_read=title)), [
                        f"onepassword.items.cloudflare-read: {title!r} must be '<Subject> - EX - <Purpose>', "
                        "with ASCII hyphens only",
                    ])

    def test_an_environment_name_needs_hyphens(self):
        manifest = minimal()
        manifest["onepassword"] = {"environments": {"plan": "EX CI \u2014 Plan"}}
        self.assertEqual(client_manifest.check_names(client_manifest.resolve(manifest)), [
            "onepassword.environments.plan: 'EX CI \u2014 Plan' is a machine name: "
            "write it 'EX CI - <Role>' with an ASCII hyphen only",
        ])

    def test_an_environment_name_rejects_every_look_alike_dash(self):
        for name, dash in LOOK_ALIKES.items():
            for environment in (f"EX CI {dash} Deploy", f"EX CI - De{dash}ploy"):
                with self.subTest(dash=name, environment=environment):
                    self.assertEqual(with_environment(deploy=environment), [
                        f"onepassword.environments.deploy: {environment!r} is a machine name: "
                        "write it 'EX CI - <Role>' with an ASCII hyphen only",
                    ])

    def test_an_environment_name_must_have_the_conventional_shape(self):
        for environment in ("Production secrets", "EX CI-Deploy", "EX - Deploy", "ZZ CI - Deploy", "EX CI -  Deploy",
                            "EX CI - Deploy - Extra", "CI - EX - Deploy"):
            with self.subTest(environment):
                self.assertEqual(with_environment(deploy=environment), [
                    f"onepassword.environments.deploy: {environment!r} is a machine name: "
                    "write it 'EX CI - <Role>' with an ASCII hyphen only",
                ])

    def test_an_environment_role_may_be_renamed(self):
        self.assertEqual(with_environment(deploy="EX CI - Apply"), [])

    def test_the_passphrase_title_needs_hyphens(self):
        for title in ("OpenTofu \u2014 EX \u2014 State Encryption", "OpenTofu \u2013 EX \u2013 State Encryption",
                      "OpenTofu - OTHER - State Encryption"):
            with self.subTest(title):
                self.assertEqual(client_manifest.check_names(with_items(passphrase=title)), [
                    f"onepassword.items.passphrase: {title!r} must be '<Subject> - EX - <Purpose>', "
                    "with ASCII hyphens only",
                ])

    def test_the_passphrase_title_rejects_every_look_alike_dash(self):
        for name, dash in LOOK_ALIKES.items():
            for title in (f"OpenTofu {dash} EX {dash} State Encryption", f"OpenTofu - EX - State{dash}Encryption"):
                with self.subTest(dash=name, title=title):
                    self.assertEqual(client_manifest.check_names(with_items(passphrase=title)), [
                        f"onepassword.items.passphrase: {title!r} must be '<Subject> - EX - <Purpose>', "
                        "with ASCII hyphens only",
                    ])

    def test_each_item_has_its_conventional_category(self):
        self.assertEqual(client_manifest.resolve(minimal())["onepassword"]["item_categories"], {
            "r2-state": "API_CREDENTIAL", "cloudflare-read": "API_CREDENTIAL", "cloudflare-write": "API_CREDENTIAL",
            "passphrase": "PASSWORD", "plan-service-account": "API_CREDENTIAL",
            "deploy-service-account": "API_CREDENTIAL", "plan-app": "SECURE_NOTE", "deploy-app": "SECURE_NOTE",
        })

    def test_a_category_override_must_match_the_convention(self):
        manifest = minimal()
        manifest["onepassword"] = {"item_categories": {
            "passphrase": "SECURE_NOTE", "plan-app": "API_CREDENTIAL", "r2-state": "API_CREDENTIAL"}}
        self.assertEqual(client_manifest.check_names(client_manifest.resolve(manifest)), [
            "onepassword.item_categories.passphrase: 'SECURE_NOTE' must be PASSWORD",
            "onepassword.item_categories.plan-app: 'API_CREDENTIAL' must be SECURE_NOTE",
        ])

    def test_a_service_account_token_uses_1passwords_own_title(self):
        for title in ("EX OpenTofu Plan Token", "Service Account Auth Token - EX OpenTofu Plan",
                      "Service Account Auth Token: EX Plan"):
            with self.subTest(title):
                self.assertEqual(client_manifest.check_names(with_items(plan_service_account=title)), [
                    f"onepassword.items.plan-service-account: {title!r} must be 1Password's own title, "
                    "'Service Account Auth Token: EX OpenTofu Plan'",
                ])

    def test_a_github_app_item_uses_a_hyphen(self):
        for title in ("GitHub App \u2013 EX OpenTofu Deploy", "GitHub App \u2014 EX OpenTofu Deploy",
                      "GitHub App: EX OpenTofu Deploy", "EX OpenTofu Deploy"):
            with self.subTest(title):
                self.assertEqual(client_manifest.check_names(with_items(deploy_app=title)), [
                    f"onepassword.items.deploy-app: {title!r} must be the SECURE_NOTE title "
                    "'GitHub App - EX OpenTofu Deploy', with one ASCII hyphen and no other dash",
                ])

    def test_a_github_app_item_rejects_every_look_alike_dash(self):
        for name, dash in LOOK_ALIKES.items():
            with self.subTest(dash=name):
                title = f"GitHub App {dash} EX OpenTofu Deploy"
                self.assertEqual(client_manifest.check_names(with_items(deploy_app=title)), [
                    f"onepassword.items.deploy-app: {title!r} must be the SECURE_NOTE title "
                    "'GitHub App - EX OpenTofu Deploy', with one ASCII hyphen and no other dash",
                ])

    def test_a_github_app_title_has_no_dash_besides_its_hyphen(self):
        for name, dash in {"U+002D hyphen-minus": "-", **LOOK_ALIKES}.items():
            with self.subTest(dash=name):
                manifest = minimal()
                manifest["github_apps"] = {"deploy": f"EX OpenTofu{dash}Deploy"}
                title = f"GitHub App - EX OpenTofu{dash}Deploy"
                self.assertEqual(client_manifest.check_names(client_manifest.resolve(manifest)), [
                    f"onepassword.items.deploy-app: {title!r} must be the SECURE_NOTE title "
                    f"{title!r}, with one ASCII hyphen and no other dash",
                ])

    def test_every_violation_is_reported(self):
        violations = client_manifest.check_names(with_items(
            r2_state="Cloudflare \u2014 EX \u2014 OpenTofu State",
            passphrase="OpenTofu \u2014 EX \u2014 State Encryption",
            plan_app="GitHub App \u2013 EX OpenTofu Plan",
        ))
        self.assertEqual([v.split(":")[0] for v in violations], [
            "onepassword.items.r2-state", "onepassword.items.passphrase", "onepassword.items.plan-app",
        ])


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
        self.assertEqual(result.stdout, "OpenTofu - EX - State Encryption\n")

    def test_check_names_prints_every_violation_and_fails(self):
        manifest = minimal()
        manifest["onepassword"] = {"items": {"passphrase": "OpenTofu \u2014 EX \u2014 State Encryption",
                                             "cloudflare-read": "Cloudflare \u2014 EX \u2014 OpenTofu Plan"}}
        result = run_cli("check-names", self.write(manifest))
        self.assertEqual(result.returncode, 1)
        self.assertEqual(len(result.stdout.splitlines()), 2, result.stdout)
        self.assertEqual(run_cli("check-names", str(FIXTURE)).returncode, 0)

    def test_authorization_reports_a_recorded_agreement(self):
        result = run_cli("authorization", str(FIXTURE), "--require")
        self.assertEqual((result.returncode, result.stdout), (0, "recorded\n"))

    def test_a_missing_agreement_warns_by_default(self):
        result = run_cli("authorization", self.write(minimal()))
        self.assertEqual((result.returncode, result.stdout), (0, "missing\n"))
        self.assertIn("warning", result.stderr)

    def test_a_missing_agreement_is_refused_when_required(self):
        result = run_cli("authorization", self.write(minimal()), "--require")
        self.assertEqual((result.returncode, result.stdout), (1, "missing\n"))
        self.assertIn("refusing", result.stderr)

    def test_zone_id_prints_the_zone_or_refuses_before_the_domain_is_bought(self):
        result = run_cli("zone-id", str(FIXTURE))
        self.assertEqual((result.returncode, result.stdout), (0, "fedcba9876543210fedcba9876543210\n"))
        result = run_cli("zone-id", self.write(client_manifest.resolve(minimal())))
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertIn("no zone_id for example.com", result.stderr)

    def test_an_unreadable_manifest_fails_cleanly(self):
        result = run_cli("resolve", "/nonexistent/client.json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Can't read the client manifest", result.stderr)


if __name__ == "__main__":
    unittest.main()
