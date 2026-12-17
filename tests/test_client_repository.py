"""The client repository generator: a client manifest in, a client infrastructure repository out.

The sample client in examples/client is the generator's output for examples/client-manifest.json, so the two can't
drift. Other tests generate for a second, unrelated manifest, so nothing the sample client names can leak through.
"""

import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import registry_fixture  # noqa: F401  Puts the CI modules on the import path.
import client_manifest
import client_repository
import stacks
from workflow_harness import Harness
from workflow_yaml import load


ROOT = Path(__file__).resolve().parents[1]
GENERATOR = ROOT / "scripts/client_repository.py"
# A client unrelated to the sample client: no value here appears in examples/client.
OTHER = {
    "code": "QZ",
    "display_name": "Quux Garden Care",
    "organization": "quux-garden",
    "domain": "quuxgarden.net",
    "email_on_domain": False,
    "authorization": "missing",
}
TAG = "v9.9.9"


def generate(manifest=None, tag=TAG, website=False):
    return client_repository.generate(client_manifest.resolve(manifest or OTHER), tag, website=website)


class GeneratedRepository(unittest.TestCase):
    def write(self, files):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        client_repository.write(files, Path(directory.name))
        return Path(directory.name)


class RegistryTest(GeneratedRepository):
    def load(self, client):
        with patch.dict(os.environ, {"OPENTOFU_CLIENT_ROOT": str(client)}):
            os.environ.pop("OPENTOFU_CLIENT_CONFIG", None)
            return stacks.load_stacks()

    def test_the_registry_holds_the_zone_repositories_and_organization_stacks(self):
        registered = self.load(self.write(generate()))
        self.assertEqual(
            {name: (stack["root"], stack["state_identity"], stack["credential_profile"])
             for name, stack in registered.items()},
            {
                "quuxgarden-zone": ("stacks/cloudflare/zone/quuxgarden.net", "cloudflare-zone-quuxgarden-net",
                                    "cloudflare-zone"),
                "github-repositories": ("stacks/github/repositories", "github-repositories", "github-repositories"),
                "github-organization": ("stacks/github/organization", "github-organization", "github-repositories"),
            },
        )

    def test_the_website_stack_is_registered_only_when_asked_for(self):
        registered = self.load(self.write(generate(website=True)))
        self.assertEqual(
            (registered["quuxgarden-website"]["root"], registered["quuxgarden-website"]["credential_profile"]),
            ("stacks/website/quuxgarden.net", "website-hosting"),
        )
        self.assertEqual(list(registered), ["quuxgarden-zone", "github-repositories", "github-organization",
                                            "quuxgarden-website"])


class CallersTest(GeneratedRepository):
    def test_the_callers_are_the_sample_clients_callers_at_the_requested_tag(self):
        files = generate()
        sample = ROOT / "examples/client/.github/workflows"
        callers = sorted(path for path in files if path.startswith(".github/workflows/opentofu-"))
        self.assertEqual(callers, [f".github/workflows/opentofu-{name}.yml"
                                   for name in ("adoption", "apply", "plan", "preview")])
        for path in callers:
            with self.subTest(path):
                expected = (sample / Path(path).name).read_text().replace(f"@{Harness.DEFAULT_TAG}\n", f"@{TAG}\n")
                self.assertEqual(files[path], expected)
                self.assertIn(f"rm-industries/opentofu-platform/.github/workflows/{Path(path).name}@{TAG}\n",
                              files[path])

    def test_the_preview_caller_reruns_on_edited(self):
        preview = load(generate()[".github/workflows/opentofu-preview.yml"])
        self.assertEqual(preview["on"]["pull_request_target"]["types"],
                         ["opened", "reopened", "synchronize", "edited"])

    def test_dependabot_bumps_the_platform_tag_in_every_caller_together(self):
        config = load(generate()[".github/dependabot.yml"])
        self.assertEqual(config["updates"], [{
            "package-ecosystem": "github-actions", "directory": "/", "schedule": {"interval": "weekly"},
            "groups": {"opentofu-platform": {"patterns": ["rm-industries/opentofu-platform*"]}},
        }])

    def test_pull_requests_are_validated_with_pinned_actions_and_no_credentials(self):
        files = generate()
        workflows = sorted(path for path in files if path.startswith(".github/workflows/"))
        self.assertEqual([path for path in workflows if not Path(path).name.startswith("opentofu-")],
                         [".github/workflows/validate.yml"])
        text = files[".github/workflows/validate.yml"]
        validate = load(text)
        self.assertEqual(validate["on"], {"pull_request": None})
        self.assertEqual(validate["permissions"], {"contents": "read"})
        self.assertEqual(sorted(validate["jobs"]),
                         ["formatting-and-opentofu", "platform-upgrade", "secret-scanning", "stack-guards"])
        self.assertNotIn("secrets.", text)
        upgrade = validate["jobs"]["platform-upgrade"]
        self.assertNotIn("environment", upgrade)
        self.assertEqual(upgrade["permissions"], {})
        checkout, sample = upgrade["steps"]
        self.assertEqual(checkout["with"]["repository"], "rm-industries/opentofu-platform")
        self.assertEqual(checkout["with"]["ref"], "${{ needs.stack-guards.outputs.proposed }}")
        self.assertEqual(str(checkout["with"]["persist-credentials"]).lower(), "false")
        self.assertEqual(sample["run"], "python3 -m unittest discover -s tests -p test_sample_client.py")
        # Every action is pinned by SHA, at the same commit the platform's own validation uses.
        platform = (ROOT / ".github/workflows/validate.yml").read_text()
        uses = re.findall(r"uses: (\S+)", text)
        self.assertTrue(uses)
        for action in uses:
            self.assertRegex(action, r"@[0-9a-f]{40}$")
            self.assertIn(f"uses: {action}", platform)
        for step in ("editorconfig-checker", "tofu fmt -check -recursive", "-lockfile=readonly", "validate -no-color",
                     "gitleaks"):
            self.assertIn(step, text)
        self.assertIn("tofu_version_file: .opentofu-version", text)

    def test_upgrade_requires_one_exact_ref_for_every_caller(self):
        for ref in (TAG, "a" * 40):
            result = subprocess.run([sys.executable, "tests/platform_ref.py"], cwd=self.write(generate(tag=ref)),
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), "refs/tags/" + ref if ref == TAG else ref)
        for ref in ("main", "v1", "v1.2.3", "a" * 40):
            with self.subTest(ref=ref):
                files = generate()
                path = ".github/workflows/opentofu-plan.yml"
                files[path] = files[path].replace("@" + TAG, "@" + ref)
                result = subprocess.run([sys.executable, "tests/platform_ref.py"], cwd=self.write(files),
                                        capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("same exact", result.stderr)

    def test_a_new_push_cancels_the_pull_requests_superseded_validation(self):
        validate = load(generate()[".github/workflows/validate.yml"])
        self.assertEqual(validate["concurrency"], {"group": "${{ github.workflow }}-${{ github.ref }}",
                                                   "cancel-in-progress": True})

    def test_a_tag_must_be_a_release_tag_or_a_commit(self):
        for tag in ("main", "v1", "v1.2", "latest", "1.2.3", "v1.2.3\n"):
            with self.subTest(tag), self.assertRaisesRegex(client_repository.GeneratorError, "release tag"):
                generate(tag=tag)
        self.assertIn("@" + "a" * 40 + "\n", generate(tag="a" * 40)[".github/workflows/opentofu-plan.yml"])


class RepositoryFilesTest(unittest.TestCase):
    def test_gitignore_keeps_agent_worktrees_state_and_variables_out(self):
        ignored = generate()[".gitignore"].splitlines()
        for pattern in (".claude/worktrees/", "*.tfstate", "*.tfvars", ".terraform/", "!.terraform.lock.hcl"):
            self.assertIn(pattern, ignored)

    def test_editorconfig_matches_the_platforms(self):
        self.assertEqual(generate()[".editorconfig"], (ROOT / ".editorconfig").read_text())

    def test_agents_md_points_to_the_local_plan_the_policy_first_rule_and_the_registry(self):
        agents = generate()["AGENTS.md"]
        for pointer in ("scripts/local-plan.sh", "Land the policy change first", "opentofu-stacks.json", "stacks/",
                        "tests/test_stack_guards.py"):
            self.assertIn(pointer, agents)

    def test_the_client_configuration_names_the_zone_and_the_website_only_with_its_stack(self):
        self.assertEqual(json.loads(generate()["opentofu-client.json"]), {"zone": "quuxgarden.net"})
        self.assertEqual(json.loads(generate(website=True)["opentofu-client.json"]), {
            "zone": "quuxgarden.net",
            "website": {"repository": "quux-garden.github.io", "pages_project": "quux-garden"},
        })

    def test_the_client_configuration_names_the_non_production_website_when_the_manifest_has_one(self):
        files = generate({**OTHER, "website_staging": {"host": "preview"}}, website=True)
        self.assertEqual(json.loads(files["opentofu-client.json"])["website"]["staging"],
                         {"pages_project": "quux-garden-preview", "environment": "preview", "host": "preview"})
        with self.assertRaisesRegex(client_repository.GeneratorError, "--website"):
            generate({**OTHER, "website_staging": {"host": "preview"}})

    def test_each_stack_locks_exactly_the_providers_it_requires(self):
        files = generate(website=True)
        for stack in json.loads(files["opentofu-stacks.json"]).values():
            with self.subTest(stack["root"]):
                configuration = "".join(text for path, text in files.items()
                                        if path.startswith(stack["root"] + "/") and path.endswith(".tf"))
                required = set(re.findall(r'source\s*=\s*"([^"]+)"', configuration))
                locked = re.findall(r'^provider "registry\.opentofu\.org/([^"]+)" \{',
                                    files[stack["root"] + "/.terraform.lock.hcl"], re.M)
                self.assertTrue(required)
                self.assertEqual(sorted(locked), sorted(required))


class StacksTest(unittest.TestCase):
    ZONE = "stacks/cloudflare/zone/quuxgarden.net"

    def test_a_domain_without_email_refuses_mail_with_null_mx_spf_and_dmarc(self):
        files = generate()
        email = files[f"{self.ZONE}/email.tf"]
        self.assertIn('name     = "quuxgarden.net"\n  type     = "MX"\n  content  = "."', email)
        self.assertIn('content = "\\"v=spf1 -all\\""', email)
        self.assertIn('name    = "_dmarc.quuxgarden.net"', email)
        self.assertIn('p=reject;', email)

    def test_a_domain_with_email_gets_no_email_records(self):
        files = generate({**OTHER, "email_on_domain": True})
        self.assertNotIn(f"{self.ZONE}/email.tf", files)
        self.assertNotIn("cloudflare_dns_record", "".join(text for path, text in files.items()
                                                         if path.startswith(self.ZONE)))
        self.assertIn("`quuxgarden.net` uses email", files["README.md"])

    def test_the_repositories_stack_adopts_this_public_repository_by_its_manifest_name(self):
        files = generate({**OTHER, "infrastructure_repository": "quux-infra"})
        self.assertIn('owner = "quux-garden"', files["stacks/github/repositories/repositories.tf"])
        self.assertRegex(files["stacks/github/repositories/repositories.tf"],
                         r'resource "github_repository" "infrastructure" \{\n  name += "quux-infra"\n'
                         r'  visibility += "public"\n')
        imports = [line for line in files["stacks/github/repositories/imports.txt"].splitlines()
                   if not line.startswith("#")]
        self.assertEqual(imports, ["github_repository.infrastructure quux-infra"])

    def test_every_stack_stores_its_state_in_the_manifests_bucket_under_its_own_key(self):
        files = generate({**OTHER, "state_bucket": "quux-state"}, website=True)
        keys = []
        for stack in json.loads(files["opentofu-stacks.json"]).values():
            versions = files[stack["root"] + "/versions.tf"]
            self.assertIn('bucket                      = "quux-state"', versions)
            self.assertIn(f'required_version = "= {(ROOT / ".opentofu-version").read_text().strip()}"', versions)
            keys.append(re.search(r'key += "([^"]+)"', versions)[1])
        self.assertEqual(keys, [
            "cloudflare/zone/quuxgarden.net/terraform.tfstate", "github/repositories/terraform.tfstate",
            "github/organization/terraform.tfstate", "website/quuxgarden.net/terraform.tfstate",
        ])

    def test_the_website_stack_creates_no_token_and_seals_the_deploy_secret_from_two_locals(self):
        files = generate(website=True)
        root = "stacks/website/quuxgarden.net"
        stack = "".join(text for path, text in files.items() if path.startswith(f"{root}/") and path.endswith(".tf"))
        self.assertNotIn(f"{root}/deploy-token.tf", files)
        self.assertNotIn("cloudflare_account_token", stack)
        self.assertNotIn("permission_groups", stack)
        github = files[f"{root}/github.tf"]
        secret = re.search(r'resource "github_actions_environment_secret" "cloudflare_api_token" \{(.*?)\n\}',
                           github, re.S)[1]
        self.assertIn("value_encrypted = local.cloudflare_api_token_ciphertext\n", secret)
        self.assertIn("key_id          = local.cloudflare_api_token_key_id\n", secret)
        self.assertNotRegex(secret, r"\n\s*(value|plaintext_value)\s*=")
        self.assertNotIn("ignore_changes", secret)
        # A skill fills the secret by replacing this one locals block, which holds only the two placeholders.
        locals_block = re.findall(r"^locals \{\n(.*?)^\}\n", github, re.M | re.S)
        self.assertEqual(len(locals_block), 1)
        self.assertEqual(re.findall(r"^  (\w+) += ", locals_block[0], re.M),
                         ["cloudflare_api_token_ciphertext", "cloudflare_api_token_key_id"])
        for command in ("gh secret set CLOUDFLARE_API_TOKEN --no-store --env production --repo "
                        "quux-garden/quux-garden.github.io",
                        "gh api repos/quux-garden/quux-garden.github.io/environments/production/secrets/public-key "
                        "--jq .key_id"):
            self.assertIn(command, github)

    def test_the_non_production_website_is_its_own_project_environment_and_access_gate(self):
        root = "stacks/website/quuxgarden.net"
        self.assertNotIn(f"{root}/staging.tf", generate(website=True))
        files = generate({**OTHER, "website_staging": {"host": "preview", "environment": "staging"}}, website=True)
        staging = files[f"{root}/staging.tf"]
        # The environment deploys only from the branch, which defaults to the host.
        for line in ('name              = "quux-garden-preview"', 'production_branch = "preview"',
                     'environment = "staging"', 'branch_pattern = "preview"', 'name    = "preview.${local.website_domain}"',
                     'type             = "self_hosted"', 'domain           = "preview.${local.website_domain}"',
                     'decision   = "allow"', 'decision   = "non_identity"',
                     "gh secret set CLOUDFLARE_API_TOKEN --no-store --env staging --repo "
                     "quux-garden/quux-garden.github.io"):
            self.assertIn(line, staging)
        for name, attribute in (("CF_ACCESS_CLIENT_ID", "client_id"), ("CF_ACCESS_CLIENT_SECRET", "client_secret")):
            secret = re.search(rf'secret_name = "{name}"\n(.*?)\n\}}', staging, re.S)
            self.assertIsNotNone(secret, name)
            self.assertIn(f"value       = cloudflare_zero_trust_access_service_token.staging.{attribute}", secret[1])
        emails = re.search(r'variable "access_emails" \{(.*?)\n\}', staging, re.S)[1]
        self.assertRegex(emails, r"\n\s*sensitive\s*=\s*true\n")
        self.assertIn("preview.quuxgarden.net", files["README.md"])

    def test_the_non_production_website_deploys_from_the_manifests_branch(self):
        files = generate({**OTHER, "website_staging": {"host": "preview", "branch": "next"}}, website=True)
        staging = files["stacks/website/quuxgarden.net/staging.tf"]
        self.assertIn('production_branch = "next"', staging)
        self.assertIn('branch_pattern = "next"', staging)
        self.assertIn("deployed from the `next` branch", files["README.md"])

    def test_the_organization_stack_names_the_organization_from_the_manifest(self):
        organization = generate()["stacks/github/organization/organization.tf"]
        self.assertIn('owner = "quux-garden"', organization)
        self.assertIn('name          = "Quux Garden Care"', organization)


class StackGuardsTest(GeneratedRepository):
    """The generated Stack guards check: the client repository's own test of what the platform's policy can't see."""

    WEBSITE = "stacks/website/quuxgarden.net"
    SECRET = re.compile(r'(resource "github_actions_environment_secret" "cloudflare_api_token" \{)(.*?)(\n\})', re.S)

    def guards(self, files):
        client = self.write(files)
        return subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"], cwd=client,
                              capture_output=True, text=True)

    def assertRefused(self, files):
        result = self.guards(files)
        # A failed guard, not an error in the guard itself.
        self.assertRegex(result.stderr, r"\nFAILED \(failures=\d+\)\n", result.stderr)

    def test_validation_runs_the_guards(self):
        validate = load(generate()[".github/workflows/validate.yml"])
        guards = validate["jobs"]["stack-guards"]
        self.assertEqual(guards["name"], "Stack guards")
        self.assertIn("python3 -m unittest discover -s tests", [step.get("run") for step in guards["steps"]])

    def test_the_generated_repository_passes_its_guards_with_or_without_the_website(self):
        staging = {**OTHER, "website_staging": {"host": "preview"}}
        for website, manifest in ((False, OTHER), (True, OTHER), (True, staging)):
            with self.subTest(website=website, staging=manifest is staging):
                result = self.guards(generate(manifest, website=website))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertRegex(result.stderr, r"Ran [1-9]\d* tests?")

    def test_the_guards_refuse_a_deploy_secret_that_isnt_sealed(self):
        def secret(files, change):
            github = files[f"{self.WEBSITE}/github.tf"]
            files[f"{self.WEBSITE}/github.tf"] = self.SECRET.sub(
                lambda match: match[1] + change(match[2]) + match[3], github)
            return files

        cases = {
            "a plain value": lambda body: body.replace(
                "value_encrypted = local.cloudflare_api_token_ciphertext\n  key_id          = "
                "local.cloudflare_api_token_key_id\n", 'value = "fixture"\n'),
            "a plaintext value beside the ciphertext": lambda body: body + '\n  plaintext_value = "fixture"',
            "ignore_changes": lambda body: body.replace(
                "  lifecycle {\n", "  lifecycle {\n    ignore_changes = [value_encrypted]\n"),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.assertRefused(secret(generate(website=True), change))
        staging = generate({**OTHER, "website_staging": {"host": "preview"}}, website=True)
        staging[f"{self.WEBSITE}/staging.tf"] = staging[f"{self.WEBSITE}/staging.tf"].replace(
            "value_encrypted = local.staging_cloudflare_api_token_ciphertext\n  key_id          = "
            "local.staging_cloudflare_api_token_key_id\n", 'value = "fixture"\n')
        with self.subTest("a plain value in the non-production environment"):
            self.assertRefused(staging)
        for value in ('"fixture"', "cloudflare_zero_trust_access_service_token.staging.id",
                      "var.access_emails[0]"):
            with self.subTest(access_credential=value):
                files = generate({**OTHER, "website_staging": {"host": "preview"}}, website=True)
                files[f"{self.WEBSITE}/staging.tf"] = files[f"{self.WEBSITE}/staging.tf"].replace(
                    "value       = cloudflare_zero_trust_access_service_token.staging.client_secret",
                    f"value       = {value}")
                self.assertRefused(files)

    def test_the_guards_refuse_a_cloudflare_token_anywhere_in_the_repository(self):
        token = 'resource "cloudflare_account_token" "deploy" {\n  account_id = "fixture"\n  name       = "fixture"\n}\n'
        for website, path in ((True, f"{self.WEBSITE}/deploy-token.tf"),
                              (False, "stacks/cloudflare/zone/quuxgarden.net/token.tf")):
            with self.subTest(path):
                files = generate(website=website)
                files[path] = token
                self.assertRefused(files)

    def test_inherited_hosting_profile_still_requires_the_deploy_secret(self):
        files = generate(website=True)
        registry = json.loads(files["opentofu-stacks.json"])
        for entry in registry.values():
            if entry["root"] == self.WEBSITE:
                del entry["credential_profile"]
        files["opentofu-stacks.json"] = json.dumps(registry)
        files["opentofu-client.json"] = json.dumps({"stack_defaults": {"credential_profile": "website-hosting"}})
        files[f"{self.WEBSITE}/github.tf"] = self.SECRET.sub("", files[f"{self.WEBSITE}/github.tf"])
        self.assertRefused(files)

    def test_the_guards_refuse_a_hosting_stack_without_the_deploy_secret(self):
        files = generate(website=True)
        files[f"{self.WEBSITE}/github.tf"] = self.SECRET.sub("", files[f"{self.WEBSITE}/github.tf"])
        self.assertRefused(files)


class ReadmeTest(unittest.TestCase):
    # What the README may name besides the manifest's values: the platform, and the stack, profile and file names
    # every client repository shares.
    PLATFORM = {"github.com/rm-industries/opentofu-platform", "rm-industries/opentofu-platform", "github.com",
                "github.com/integrations/terraform-provider-github/issues/2108",
                "integrations/terraform-provider-github#2108", "integrations/terraform-provider-github",
                "integrations/github",
                "opentofu-stacks.json", "opentofu-client.json", ".github/workflows", "github/workflows"}
    SHARED = {"github-repositories", "github-organization", "cloudflare-zone", "website-hosting", "production",
              "www", "-all", "p=reject", "stacks/github/repositories", "stacks/github/organization", "ignore_changes",
              "github_organization_settings", "imports.txt", "stacks/github/organization/imports.txt",
              "organization.tf", "opentofu-adoption.yml"}
    # Every capitalized word the README may use that isn't the client's: products, acronyms and headings.
    VOCABULARY = {
        "App", "Before", "Cloudflare", "Credential", "DMARC", "DNSSEC", "Decisions", "Dependabot", "Email", "Everything",
        "GitHub", "ID", "IDs", "MX", "Manages", "OpenTofu", "Organization", "PR", "Pages", "Public", "Pull", "README", "Resource",
        "RM", "Root", "Rotate", "SPF", "Secrets", "Stack", "Stacks", "TLS", "The", "This", "Upgrading", "Website",
        "Workflows", "Write",
    }

    def manifest_values(self, resolved):
        def strings(value):
            if isinstance(value, dict):
                return [text for item in value.values() for text in strings(item)]
            return [value] if isinstance(value, str) else []
        # Stack IDs start with the domain's first label.
        return set(strings(resolved)) | {client_manifest.website_repository(resolved),
                                         resolved["domain"].split(".")[0]}

    def test_the_readme_names_nothing_that_isnt_in_the_manifest(self):
        resolved = client_manifest.resolve(OTHER)
        readme = client_repository.generate(resolved, TAG, website=True)["README.md"]
        values = self.manifest_values(resolved)
        # The sample client's names never leak into another client's README.
        self.assertNotIn("example", readme.lower())
        names = set(re.findall(r"`([^`]+)`", readme))
        names |= set(re.findall(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)+\b", readme.lower()))
        names |= set(re.findall(r"\b[\w.-]+/[\w./-]+", readme))
        names |= set(re.findall(r"^# (.+) infrastructure$", readme, re.M))
        # A capitalized word is the client's own name, or plain vocabulary.
        names |= set(re.findall(r"\b[A-Z][A-Za-z0-9]*", readme)) - self.VOCABULARY
        for name in sorted(names):
            with self.subTest(name):
                self.assertTrue(
                    name in self.PLATFORM | self.SHARED or re.fullmatch(r"\d+(\.\d+)+", name)
                    or any(value in name or name in value.split() for value in values),
                    f"{name!r} is neither in the manifest nor shared by every client",
                )

    def test_the_readme_says_rms_control_plane_creates_the_deploy_token_and_this_repository_holds_it_sealed(self):
        readme = generate(website=True)["README.md"]
        decision = re.search(r"^- \*\*Website:\*\* (.*)$", readme, re.M)[1]
        for text in ("RM's control plane creates", "sealed with the `production` environment's public key",
                     "**Stack guards**", "reviewed PR"):
            self.assertIn(text, decision)
        self.assertNotIn("OpenTofu creates", readme)
        self.assertNotIn("delete opt-in", readme)

    def test_the_readme_says_resource_ids_are_public_and_secrets_and_state_never_are(self):
        readme = generate()["README.md"]
        self.assertIn("Resource IDs, such as the zone, account and App installation IDs, are public by design. "
                      "Secrets and state never are", readme)
        self.assertIn("(https://github.com/rm-industries/opentofu-platform#readme)", readme)

    def test_the_readme_says_the_onboarding_applies_the_outside_contributor_approval(self):
        readme = generate()["README.md"]
        self.assertIn("Workflows from outside contributors need approval", readme)
        self.assertIn("onboarding's security phase", readme)
        self.assertIn("(https://github.com/integrations/terraform-provider-github/issues/2108)", readme)
        # The provider version the README names is the one the stacks lock.
        version = re.search(r'integrations/github" \{\n  version += "([^"]+)"',
                            generate()["stacks/github/organization/.terraform.lock.hcl"])[1]
        self.assertIn(f"pins ({version})", readme)

    def test_the_readme_says_the_organization_settings_are_adopted_never_created(self):
        readme = generate()["README.md"]
        self.assertIn("**Organization settings are adopted, never created.**", readme)
        self.assertIn("`stacks/github/organization/imports.txt`", readme)
        self.assertIn("opentofu-adoption.yml", readme)

    def test_the_readme_lists_each_registered_stack(self):
        files = generate(website=True)
        for stack_id, stack in json.loads(files["opentofu-stacks.json"]).items():
            self.assertIn(f"| `{stack_id}` | `{stack['root']}` | `{stack['credential_profile']}` |", files["README.md"])
        self.assertNotIn("website", generate()["README.md"].lower())


class SampleClientTest(unittest.TestCase):
    MANIFEST = ROOT / "examples/client-manifest.json"

    def test_the_sample_client_is_the_generators_output_for_its_manifest(self):
        # Regenerate it with: python3 scripts/client_repository.py --manifest examples/client-manifest.json \
        #   --tag <Harness.DEFAULT_TAG> --website --output examples/client
        client = ROOT / "examples/client"
        committed = {
            path.relative_to(client).as_posix(): path.read_text()
            for path in client.rglob("*")
            if path.is_file() and ".terraform" not in path.relative_to(client).parts
        }
        generated = client_repository.generate(client_manifest.load(self.MANIFEST), Harness.DEFAULT_TAG,
                                               website=True)
        self.assertEqual(sorted(committed), sorted(generated))
        for path, text in generated.items():
            with self.subTest(path):
                self.assertEqual(committed[path], text)


class CommandTest(unittest.TestCase):
    def run_generator(self, *args):
        return subprocess.run([sys.executable, GENERATOR, *args], capture_output=True, text=True)

    def test_the_command_writes_the_repository_from_a_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest, output = Path(directory, "client.json"), Path(directory, "client")
            manifest.write_text(json.dumps(OTHER))
            result = self.run_generator("--manifest", str(manifest), "--tag", TAG, "--output", str(output))
            self.assertEqual(result.returncode, 0, result.stderr)
            written = {path.relative_to(output).as_posix(): path.read_text()
                       for path in output.rglob("*") if path.is_file()}
            self.assertEqual(written, generate())

    def test_the_command_never_overwrites_a_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest, output = Path(directory, "client.json"), Path(directory, "client")
            manifest.write_text(json.dumps(OTHER))
            output.mkdir()
            (output / "README.md").write_text("mine\n")
            result = self.run_generator("--manifest", str(manifest), "--tag", TAG, "--output", str(output))
            self.assertEqual(result.returncode, 1)
            self.assertIn("isn't an empty directory", result.stderr)
            self.assertEqual([path.name for path in output.iterdir()], ["README.md"])

    def test_the_command_refuses_an_invalid_manifest_with_every_error(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest, output = Path(directory, "client.json"), Path(directory, "client")
            manifest.write_text(json.dumps({**OTHER, "domain": "Not A Domain", "code": "x"}))
            result = self.run_generator("--manifest", str(manifest), "--tag", TAG, "--output", str(output))
            self.assertEqual(result.returncode, 1)
            self.assertIn("domain:", result.stderr)
            self.assertIn("code:", result.stderr)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
