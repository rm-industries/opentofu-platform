"""The website hosting stack's plans, from plan JSON: readable previews, policy and approval."""

from contextlib import redirect_stdout
import copy
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from registry_fixture import REGISTRY, WEBSITE_ENTRY, WEBSITE_STACK, registered_stacks
import test_stack_preview


RENDERER = Path(__file__).resolve().parents[1] / "scripts/plan_rendering.py"
PROFILE = "website-hosting"
CLOUDFLARE = "registry.opentofu.org/cloudflare/cloudflare"
GITHUB = "registry.opentofu.org/integrations/github"
ACCOUNT = "0123456789abcdef0123456789abcdef"
ZONE = "fedcba9876543210fedcba9876543210"
APEX = "example.com"
APEX_EXPRESSION = 'http.host eq "example.com"'
TARGET_EXPRESSION = 'concat("https://www.example.com", http.request.uri.path)'
PERMISSION_GROUP = "8d28297797f24fb8a0c332fe0866ec89"
REPOSITORY = "example-org.github.io"
TOKEN_NAME = "example-org website Pages deploy"
# Fixture secret values. None of them may ever appear in rendered output.
OLD_TOKEN = "old-deploy-token-value-fixture"
NEW_TOKEN = "new-deploy-token-value-fixture"
ACCOUNT_SECRET = "account-id-secret-value-fixture"
NEW_ACCOUNT_SECRET = "changed-account-id-secret-value-fixture"
SECRETS = (OLD_TOKEN, NEW_TOKEN, ACCOUNT_SECRET, NEW_ACCOUNT_SECRET)

# The parts of the pinned provider schemas that decide which unknown values are computed.
SCHEMAS = {
    CLOUDFLARE: {"resource_schemas": {
        "cloudflare_pages_project": {"block": {"attributes": {
            "id": {"computed": True}, "subdomain": {"computed": True}, "created_on": {"computed": True},
            "domains": {"computed": True}, "build_config": {"optional": True, "computed": True},
            "deployment_configs": {"optional": True, "computed": True}, "source": {"optional": True},
            "name": {"required": True}, "production_branch": {"required": True}, "account_id": {"required": True},
        }}},
        "cloudflare_account_token": {"block": {"attributes": {
            "id": {"computed": True}, "value": {"computed": True, "sensitive": True},
            "status": {"optional": True, "computed": True}, "issued_on": {"computed": True},
            "modified_on": {"computed": True}, "token_prefix": {"computed": True}, "token_suffix": {"computed": True},
            "name": {"required": True}, "policies": {"required": True}, "account_id": {"required": True},
            "expires_on": {"optional": True},
        }}},
        "cloudflare_pages_domain": {"block": {"attributes": {
            "id": {"computed": True}, "domain_id": {"computed": True}, "status": {"computed": True},
            "created_on": {"computed": True}, "certificate_authority": {"computed": True},
            "zone_tag": {"computed": True}, "validation_data": {"computed": True},
            "verification_data": {"computed": True},
            "account_id": {"required": True}, "project_name": {"required": True}, "name": {"required": True},
        }}},
        "cloudflare_dns_record": {"block": {"attributes": {
            "id": {"computed": True}, "created_on": {"computed": True}, "modified_on": {"computed": True},
            "meta": {"computed": True}, "proxiable": {"computed": True},
            "comment_modified_on": {"computed": True}, "tags_modified_on": {"computed": True},
            "content": {"optional": True, "computed": True}, "proxied": {"optional": True, "computed": True},
            "settings": {"optional": True, "computed": True}, "tags": {"optional": True, "computed": True},
            "zone_id": {"required": True}, "name": {"required": True}, "type": {"required": True},
            "ttl": {"required": True}, "comment": {"optional": True},
        }}},
        "cloudflare_ruleset": {"block": {"attributes": {
            "id": {"computed": True}, "last_updated": {"computed": True}, "version": {"computed": True},
            "zone_id": {"optional": True}, "account_id": {"optional": True}, "kind": {"required": True},
            "name": {"required": True}, "phase": {"required": True},
            "description": {"optional": True, "computed": True},
            "rules": {"optional": True, "computed": True, "nested_type": {"nesting_mode": "list", "attributes": {
                "id": {"computed": True}, "ref": {"optional": True, "computed": True},
                "action": {"required": True}, "expression": {"required": True},
                "description": {"optional": True, "computed": True}, "enabled": {"optional": True, "computed": True},
                "logging": {"optional": True, "computed": True},
                "action_parameters": {"optional": True, "computed": True, "nested_type": {
                    "nesting_mode": "single", "attributes": {
                        "from_value": {"optional": True, "nested_type": {"nesting_mode": "single", "attributes": {
                            "status_code": {"optional": True},
                            "preserve_query_string": {"optional": True, "computed": True},
                            "target_url": {"required": True},
                        }}},
                        "response": {"optional": True, "computed": True},
                    },
                }},
            }}},
        }}},
    }},
    GITHUB: {"resource_schemas": {
        "github_repository_environment": {"block": {"attributes": {
            "id": {"optional": True, "computed": True}, "repository_id": {"computed": True},
            "repository": {"required": True}, "environment": {"required": True},
        }}},
        "github_repository_environment_deployment_policy": {"block": {"attributes": {
            "id": {"optional": True, "computed": True}, "policy_id": {"computed": True},
            "repository_id": {"computed": True}, "repository": {"required": True},
            "environment": {"required": True}, "branch_pattern": {"optional": True},
        }}},
        "github_actions_environment_secret": {"block": {"attributes": {
            "id": {"optional": True, "computed": True}, "key_id": {"optional": True, "computed": True},
            "created_at": {"computed": True}, "updated_at": {"computed": True},
            "remote_updated_at": {"computed": True}, "repository_id": {"computed": True},
            "repository": {"required": True}, "environment": {"required": True}, "secret_name": {"required": True},
            "value": {"optional": True, "sensitive": True}, "plaintext_value": {"optional": True, "sensitive": True},
        }}},
    }},
}
ENVIRONMENT_REFERENCES = {"references": [
    "github_repository_environment.production.repository", "github_repository_environment.production",
]}
TOKEN_REFERENCES = {"references": [
    "cloudflare_account_token.pages_deploy.value", "cloudflare_account_token.pages_deploy",
]}
PROJECT_REFERENCES = {"references": [
    "cloudflare_pages_project.website.subdomain", "cloudflare_pages_project.website",
]}
REDIRECT_RULE = {
    "ref": "apex_to_www", "enabled": True,
    "description": "Redirect the bare domain to www, keeping the path and query string",
    "action": "redirect", "expression": APEX_EXPRESSION,
    "action_parameters": {"from_value": {
        "status_code": 301, "preserve_query_string": True, "target_url": {"expression": TARGET_EXPRESSION},
    }},
}
CONFIGURATION = {
    "cloudflare_pages_project.website": ["account_id", "name", "production_branch"],
    "cloudflare_account_token.pages_deploy": ["account_id", "name", "policies"],
    "cloudflare_pages_domain.www": ["account_id", "project_name", "name"],
    "cloudflare_dns_record.apex": ["zone_id", "name", "type", "content", "proxied", "ttl", "comment"],
    "cloudflare_dns_record.www": {"zone_id": {"constant_value": "fixture"}, "name": {"constant_value": f"www.{APEX}"},
                                  "type": {"constant_value": "CNAME"}, "content": PROJECT_REFERENCES,
                                  "proxied": {"constant_value": True}, "ttl": {"constant_value": 1},
                                  "comment": {"constant_value": "fixture"}},
    "cloudflare_ruleset.redirects": {
        "zone_id": {"constant_value": "fixture"}, "kind": {"constant_value": "zone"},
        "name": {"constant_value": "fixture"}, "phase": {"constant_value": "http_request_dynamic_redirect"},
        "description": {"constant_value": "fixture"}, "rules": {"constant_value": [REDIRECT_RULE]},
    },
    "github_repository_environment.production": ["repository", "environment", "deployment_branch_policy"],
    "github_repository_environment_deployment_policy.main": ["repository", "environment", "branch_pattern"],
    "github_actions_environment_secret.cloudflare_account_id": ["repository", "environment", "secret_name", "value"],
    "github_actions_environment_secret.cloudflare_api_token": ["repository", "environment", "secret_name", "value"],
}


def resource(address, actions, before, after, unknown=None, before_sensitive=None, after_sensitive=None):
    resource_type, name = address.split(".")
    return {
        "address": address, "mode": "managed", "type": resource_type, "name": name,
        "provider_name": CLOUDFLARE if resource_type.startswith("cloudflare_") else GITHUB,
        "change": {
            "actions": actions, "before": before, "after": after, "after_unknown": unknown or {},
            "before_sensitive": False if before is None else before_sensitive or {},
            "after_sensitive": False if after is None else after_sensitive or {},
        },
    }


def token_values(value=None):
    values = {
        "account_id": ACCOUNT, "name": TOKEN_NAME, "expires_on": None, "not_before": None, "condition": None,
        "policies": [{
            "effect": "allow", "permission_groups": [{"id": PERMISSION_GROUP}],
            "resources": json.dumps({f"com.cloudflare.api.account.{ACCOUNT}": "*"}),
        }],
    }
    if value is not None:
        values.update(id="token-id", value=value, status="active")
    return values


def secret_values(name, value=None):
    values = {
        "repository": REPOSITORY, "environment": "production", "secret_name": name,
        "plaintext_value": None, "encrypted_value": None, "value_encrypted": None,
    }
    if value is not None:
        values["value"] = value
    return values


SECRET_MASK = {"value": True, "plaintext_value": True, "encrypted_value": True, "value_encrypted": True}


def hosting_plan(changes):
    configuration = {"root_module": {"resources": [
        {"address": address, "expressions": copy.deepcopy(fields) if isinstance(fields, dict) else {
            field: TOKEN_REFERENCES if address.endswith("cloudflare_api_token") and field == "value"
            else ENVIRONMENT_REFERENCES if address.startswith("github_") and field in {"repository", "environment"}
            and not address.endswith(".production")
            else {"constant_value": "fixture"}
            for field in fields
        }}
        for address, fields in CONFIGURATION.items()
    ]}}
    return {
        "format_version": "1.2", "terraform_version": "1.13.11", "errored": False, "complete": True,
        "applyable": True, "configuration": configuration, "_provider_schemas": SCHEMAS,
        "variables": {"cloudflare_account_id": {"value": ACCOUNT}, "cloudflare_zone_id": {"value": ZONE}},
        "prior_state": {"values": {"root_module": {"resources": [{
            "address": "data.cloudflare_account_api_token_permission_groups_list.pages_write",
            "mode": "data", "type": "cloudflare_account_api_token_permission_groups_list",
            "values": {"account_id": ACCOUNT, "name": "Pages Write", "result": [
                {"id": PERMISSION_GROUP, "name": "Pages Write", "scopes": ["com.cloudflare.api.account"]},
            ]},
        }]}}},
        "resource_changes": changes,
    }


def creation_plan():
    """The registration PR's plan: every resource the stack owns is created."""
    return hosting_plan([
        resource(
            "cloudflare_pages_project.website", ["create"], None,
            {"account_id": ACCOUNT, "name": "example-site", "production_branch": "main",
             "source": None},
            {"id": True, "subdomain": True, "created_on": True, "domains": True, "build_config": True,
             "deployment_configs": True},
        ),
        resource(
            "cloudflare_account_token.pages_deploy", ["create"], None, token_values(),
            {"id": True, "value": True, "status": True, "issued_on": True, "modified_on": True,
             "token_prefix": True, "token_suffix": True},
            after_sensitive={"value": True},
        ),
        resource(
            "github_repository_environment.production", ["create"], None,
            {"repository": REPOSITORY, "environment": "production", "wait_timer": 0, "can_admins_bypass": True,
             "prevent_self_review": False, "reviewers": [],
             "deployment_branch_policy": [{"protected_branches": False, "custom_branch_policies": True}]},
            {"id": True, "repository_id": True},
        ),
        resource(
            "github_repository_environment_deployment_policy.main", ["create"], None,
            {"repository": REPOSITORY, "environment": "production", "branch_pattern": "main", "tag_pattern": None},
            {"id": True, "policy_id": True, "repository_id": True},
        ),
        resource(
            "github_actions_environment_secret.cloudflare_account_id", ["create"], None,
            secret_values("CLOUDFLARE_ACCOUNT_ID", ACCOUNT_SECRET),
            {"id": True, "key_id": True, "created_at": True, "updated_at": True, "remote_updated_at": True,
             "repository_id": True},
            after_sensitive=SECRET_MASK,
        ),
        resource(
            "github_actions_environment_secret.cloudflare_api_token", ["create"], None,
            secret_values("CLOUDFLARE_API_TOKEN"),
            {"value": True, "id": True, "key_id": True, "created_at": True, "updated_at": True,
             "remote_updated_at": True, "repository_id": True},
            after_sensitive=SECRET_MASK,
        ),
        resource(
            "cloudflare_pages_domain.www", ["create"], None,
            {"account_id": ACCOUNT, "project_name": "example-site", "name": f"www.{APEX}"},
            {"id": True, "domain_id": True, "status": True, "created_on": True, "certificate_authority": True,
             "zone_tag": True, "validation_data": True, "verification_data": True},
        ),
        resource(
            "cloudflare_dns_record.apex", ["create"], None,
            {"zone_id": ZONE, "name": APEX, "type": "A", "content": "192.0.2.1", "proxied": True,
             "ttl": 1, "comment": "Website: redirect-only host, see the apex redirect rule", "priority": None,
             "data": None, "private_routing": None},
            {"id": True, "created_on": True, "modified_on": True, "meta": True, "proxiable": True,
             "settings": True, "tags": True, "comment_modified_on": True, "tags_modified_on": True},
        ),
        resource(
            "cloudflare_dns_record.www", ["create"], None,
            {"zone_id": ZONE, "name": f"www.{APEX}", "type": "CNAME", "proxied": True, "ttl": 1,
             "comment": "Website: the Cloudflare Pages project", "priority": None, "data": None, "private_routing": None},
            {"content": True, "id": True, "created_on": True, "modified_on": True, "meta": True,
             "proxiable": True, "settings": True, "tags": True, "comment_modified_on": True,
             "tags_modified_on": True},
        ),
        resource(
            "cloudflare_ruleset.redirects", ["create"], None,
            {"zone_id": ZONE, "account_id": None, "kind": "zone", "name": "Website redirects",
             "phase": "http_request_dynamic_redirect",
             "description": "Redirects for the example.com website",
             "rules": [{**REDIRECT_RULE, "action_parameters": {"from_value": {
                 **REDIRECT_RULE["action_parameters"]["from_value"],
                 "target_url": {"expression": TARGET_EXPRESSION, "value": None},
             }}}]},
            {"id": True, "last_updated": True, "version": True,
             "rules": [{"id": True, "logging": True, "action_parameters": {"response": True}}]},
        ),
    ])


def rotation_plan():
    """Rotating the deploy token replaces it and rewrites the secret from the new token."""
    return hosting_plan([
        resource(
            "cloudflare_account_token.pages_deploy", ["delete", "create"], token_values(OLD_TOKEN), token_values(),
            {"id": True, "value": True, "status": True, "issued_on": True, "modified_on": True},
            before_sensitive={"value": True}, after_sensitive={"value": True},
        ),
        resource(
            "github_actions_environment_secret.cloudflare_api_token", ["update"],
            secret_values("CLOUDFLARE_API_TOKEN", OLD_TOKEN), secret_values("CLOUDFLARE_API_TOKEN"),
            {"value": True}, before_sensitive=SECRET_MASK, after_sensitive=SECRET_MASK,
        ),
    ])


def secret_change_plan():
    """A known secret value changes in place."""
    return hosting_plan([resource(
        "github_actions_environment_secret.cloudflare_account_id", ["update"],
        secret_values("CLOUDFLARE_ACCOUNT_ID", ACCOUNT_SECRET), secret_values("CLOUDFLARE_ACCOUNT_ID", NEW_ACCOUNT_SECRET),
        before_sensitive=SECRET_MASK, after_sensitive=SECRET_MASK,
    )])


class HostingPreviewTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)

    def render(self, data, purpose="preview"):
        plan = self.folder / "plan.json"
        plan.write_text(json.dumps(data))
        result = subprocess.run(
            [sys.executable, RENDERER, str(plan), purpose, PROFILE], capture_output=True, text=True,
        )
        for secret in SECRETS:
            self.assertNotIn(secret, result.stdout + result.stderr)
        return result

    def section(self, output, address):
        """The rendered block for one resource, up to the next resource heading."""
        start = output.index(f"<code>&quot;{address.replace('_', '&#95;')}&quot;</code>")
        following = output.find("\n**", start)
        return output[start:] if following == -1 else output[start:following]

    def test_pages_project_shows_name_production_branch_and_direct_upload(self):
        result = self.render(creation_plan())
        self.assertEqual(result.returncode, 0, result.stderr)
        project = self.section(result.stdout, "cloudflare_pages_project.website")
        self.assertIn("| name | — | <code>&quot;example-site&quot;</code> |", project)
        self.assertIn("| production_branch | — | <code>&quot;main&quot;</code> |", project)
        self.assertIn("| deployment | — | Direct Upload (no Git source) |", project)

    def test_account_token_shows_policy_with_permission_group_name_and_its_value_only_as_sensitive(self):
        result = self.render(creation_plan())
        self.assertEqual(result.returncode, 0, result.stderr)
        token = self.section(result.stdout, "cloudflare_account_token.pages_deploy")
        self.assertIn(f"| name | — | <code>&quot;{TOKEN_NAME}&quot;</code> |", token)
        self.assertIn("| expires_on | — | never |", token)
        self.assertIn("| value | — | _sensitive (known after apply)_ |", token)
        self.assertIn(
            f"| <code>&quot;allow&quot;</code> | <code>Pages Write</code> (<code>&quot;{PERMISSION_GROUP}&quot;</code>) | "
            f"<code>&quot;com.cloudflare.api.account.{ACCOUNT}&quot;</code> → <code>&quot;&#42;&quot;</code> |",
            token,
        )

    def test_environment_shows_its_custom_branch_policy_allowing_only_main(self):
        result = self.render(creation_plan())
        self.assertEqual(result.returncode, 0, result.stderr)
        environment = self.section(result.stdout, "github_repository_environment.production")
        self.assertIn("| environment | — | <code>&quot;production&quot;</code> |", environment)
        self.assertIn("| deployment branches | — | selected branches (custom branch policies) |", environment)
        policy = self.section(result.stdout, "github_repository_environment_deployment_policy.main")
        self.assertIn("| branch_pattern | — | <code>&quot;main&quot;</code> |", policy)

    def test_environment_secrets_show_their_names_and_never_their_values(self):
        result = self.render(creation_plan())
        self.assertEqual(result.returncode, 0, result.stderr)
        for address, name, value in (
            ("github_actions_environment_secret.cloudflare_account_id", "CLOUDFLARE&#95;ACCOUNT&#95;ID", "_sensitive_"),
            ("github_actions_environment_secret.cloudflare_api_token", "CLOUDFLARE&#95;API&#95;TOKEN",
             "_sensitive (known after apply)_ ← <code>cloudflare&#95;account&#95;token.pages&#95;deploy.value</code>"),
        ):
            with self.subTest(address):
                secret = self.section(result.stdout, address)
                self.assertIn(f"| secret_name | — | <code>&quot;{name}&quot;</code> |", secret)
                self.assertIn(f"| value | — | {value} |", secret)

    def test_secret_values_stay_hidden_when_they_change_even_without_sensitivity_marks(self):
        changed = secret_change_plan()
        unmarked = copy.deepcopy(changed)
        unmarked["resource_changes"][0]["change"].update(before_sensitive={}, after_sensitive={})
        for data in (changed, unmarked):
            result = self.render(data)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("| value | _sensitive_ | _sensitive (changed)_ |", result.stdout)

    def test_pages_domain_shows_its_name_project_and_status(self):
        result = self.render(creation_plan())
        self.assertEqual(result.returncode, 0, result.stderr)
        domain = self.section(result.stdout, "cloudflare_pages_domain.www")
        self.assertIn(f"| name | — | <code>&quot;www.{APEX}&quot;</code> |", domain)
        self.assertIn("| project_name | — | <code>&quot;example-site&quot;</code> |", domain)
        self.assertIn("| status | — | _known after apply_ |", domain)

    def test_website_records_render_through_the_dns_record_table(self):
        result = self.render(creation_plan())
        self.assertEqual(result.returncode, 0, result.stderr)
        www = self.section(result.stdout, "cloudflare_dns_record.www")
        self.assertIn(f"| name | — | <code>&quot;www.{APEX}&quot;</code> |", www)
        self.assertIn("| type | — | <code>&quot;CNAME&quot;</code> |", www)
        self.assertIn(
            "| content | — | _known after apply_ ← "
            "<code>cloudflare&#95;pages&#95;project.website.subdomain</code> |", www,
        )
        self.assertIn("| proxied | — | <code>true</code> |", www)
        apex = self.section(result.stdout, "cloudflare_dns_record.apex")
        self.assertIn(f"| name | — | <code>&quot;{APEX}&quot;</code> |", apex)
        self.assertIn("| type | — | <code>&quot;A&quot;</code> |", apex)
        self.assertIn("| content | — | <code>&quot;192.0.2.1&quot;</code> |", apex)
        self.assertIn("| proxied | — | <code>true</code> |", apex)

    def test_redirect_ruleset_shows_its_phase_and_each_rule_readably(self):
        result = self.render(creation_plan())
        self.assertEqual(result.returncode, 0, result.stderr)
        ruleset = self.section(result.stdout, "cloudflare_ruleset.redirects")
        self.assertIn("| kind | — | <code>&quot;zone&quot;</code> |", ruleset)
        self.assertIn("| phase | — | <code>&quot;http&#95;request&#95;dynamic&#95;redirect&quot;</code> |", ruleset)
        self.assertIn("| Rule | Enabled | Match | Action | Status | Target | Query string |", ruleset)
        self.assertIn(
            "| <code>&quot;apex&#95;to&#95;www&quot;</code> | yes | host <code>example.com</code> "
            "| <code>&quot;redirect&quot;</code> | <code>301</code> "
            "| <code>concat(&quot;https://www.example.com&quot;, http.request.uri.path)</code> | kept |",
            ruleset,
        )

    def test_redirect_rule_shows_other_expressions_and_static_targets_verbatim(self):
        data = creation_plan()
        ruleset = data["resource_changes"][-1]
        before = copy.deepcopy(ruleset["change"]["after"])
        after = copy.deepcopy(before)
        rule = after["rules"][0]
        rule["expression"] = 'http.host in {"a.example" "b.example"}'
        rule["action_parameters"]["from_value"].update(
            status_code=302, preserve_query_string=False, target_url={"expression": None, "value": "https://x.example/"},
        )
        ruleset["change"].update(actions=["update"], before=before, after=after, after_unknown={},
                                 before_sensitive={}, after_sensitive={})
        data["resource_changes"] = [ruleset]
        result = self.render(data)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Rules before:", result.stdout)
        self.assertIn("Rules after:", result.stdout)
        self.assertIn(
            "| <code>http.host in {&quot;a.example&quot; &quot;b.example&quot;}</code> | <code>&quot;redirect&quot;</code> "
            "| <code>302</code> | <code>&quot;https://x.example/&quot;</code> | dropped |",
            result.stdout,
        )

    def test_token_rotation_renders_as_a_replacement_without_any_token_value(self):
        for purpose in ("preview", "delete-plan"):
            with self.subTest(purpose):
                result = self.render(rotation_plan(), purpose)
                self.assertEqual(result.returncode, 0, result.stderr)
                token = self.section(result.stdout, "cloudflare_account_token.pages_deploy")
                self.assertTrue(token.startswith("<code>") and "**Replace**" in result.stdout)
                self.assertIn("| value | _sensitive_ | _sensitive (known after apply)_ |", token)
                self.assertIn("Policies: unchanged", token)
                secret = self.section(result.stdout, "github_actions_environment_secret.cloudflare_api_token")
                self.assertIn("| value | _sensitive_ | _sensitive (known after apply)_ ← "
                              "<code>cloudflare&#95;account&#95;token.pages&#95;deploy.value</code> |", secret)
        self.assertNotEqual(self.render(rotation_plan(), "plan").returncode, 0)


class HostingPolicyTest(unittest.TestCase):
    def setUp(self):
        registered_stacks(self, {**REGISTRY, WEBSITE_STACK: WEBSITE_ENTRY})

    def fingerprint(self, data, profile=PROFILE):
        from plan_fingerprint import fingerprint

        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory, "plan.json")
            filename.write_text(json.dumps(data))
            return fingerprint(filename, WEBSITE_ENTRY["state_identity"], "fixture-key", profile)

    def configured(self, data, address):
        return next(item for item in data["configuration"]["root_module"]["resources"] if item["address"] == address)

    def test_the_unknown_value_exceptions_apply_only_to_the_website_hosting_stack(self):
        from plan_fingerprint import PreviewError

        for profile in ("cloudflare-zone", "github-repositories", None):
            with self.subTest(profile), self.assertRaisesRegex(PreviewError, "unknown material values"):
                self.fingerprint(creation_plan(), profile)

    def test_the_unknown_value_exceptions_bind_only_their_exact_targets(self):
        from plan_fingerprint import PreviewError

        cases = {}
        account_secret = creation_plan()
        secret = account_secret["resource_changes"][4]
        secret["change"]["after"].pop("value")
        secret["change"]["after_unknown"]["value"] = True
        self.configured(account_secret, secret["address"])["expressions"]["value"] = copy.deepcopy(TOKEN_REFERENCES)
        cases["another secret name"] = account_secret
        plaintext = creation_plan()
        secret = plaintext["resource_changes"][5]
        secret["change"]["after_unknown"]["plaintext_value"] = secret["change"]["after_unknown"].pop("value")
        secret["change"]["after"].pop("plaintext_value")
        expressions = self.configured(plaintext, secret["address"])["expressions"]
        expressions["plaintext_value"] = expressions.pop("value")
        cases["the plaintext value field"] = plaintext
        staging = creation_plan()
        staging["resource_changes"][5]["change"]["after"]["environment"] = "staging"
        cases["another environment"] = staging
        apex = creation_plan()
        record = apex["resource_changes"][7]
        record["change"]["after"].pop("content")
        record["change"]["after_unknown"]["content"] = True
        self.configured(apex, record["address"])["expressions"]["content"] = copy.deepcopy(PROJECT_REFERENCES)
        cases["the apex record"] = apex
        txt = creation_plan()
        txt["resource_changes"][8]["change"]["after"]["type"] = "TXT"
        cases["a www TXT record"] = txt
        for name, data in cases.items():
            with self.subTest(name), self.assertRaisesRegex(PreviewError, "unknown material values"):
                self.fingerprint(data)

    def test_the_unknown_value_exceptions_need_exactly_one_reference(self):
        from plan_fingerprint import PreviewError

        data = creation_plan()
        second = copy.deepcopy(data["resource_changes"][0])
        second["address"], second["name"] = "cloudflare_pages_project.second", "second"
        data["resource_changes"].append(second)
        self.configured(data, "cloudflare_dns_record.www")["expressions"]["content"] = {"references": [
            *PROJECT_REFERENCES["references"], "cloudflare_pages_project.second.subdomain",
            "cloudflare_pages_project.second",
        ]}
        with self.assertRaisesRegex(PreviewError, "unknown material values"):
            self.fingerprint(data)

    def test_creating_the_stack_is_routine_and_comparable(self):
        from plan_policy import rollout_policy

        data = creation_plan()
        self.assertEqual(rollout_policy(data, PROFILE), "routine")
        self.assertEqual(len(self.fingerprint(data)), 64)

    def test_the_domain_records_and_redirect_are_routine_creates(self):
        from plan_policy import rollout_policy

        data = creation_plan()
        website = {"cloudflare_pages_domain.www", "cloudflare_dns_record.apex", "cloudflare_dns_record.www",
                   "cloudflare_ruleset.redirects"}
        self.assertEqual({item["address"] for item in data["resource_changes"]} & website, website)
        self.assertEqual(rollout_policy(data, PROFILE), "routine")
        self.assertEqual(len(self.fingerprint(data)), 64)

    def test_the_www_record_may_wait_only_for_the_subdomain_of_a_project_this_plan_creates(self):
        from plan_fingerprint import PreviewError
        from plan_policy import rollout_policy

        def www(data):
            return next(item for item in data["configuration"]["root_module"]["resources"]
                        if item["address"] == "cloudflare_dns_record.www")

        cases = {}
        other = creation_plan()
        www(other)["expressions"]["content"] = {"references": ["terraform_data.elsewhere.output",
                                                                "terraform_data.elsewhere"]}
        cases["other source"] = other
        mixed = creation_plan()
        www(mixed)["expressions"]["content"] = {"references": [*PROJECT_REFERENCES["references"], "var.suffix"]}
        cases["mixed source"] = mixed
        existing = creation_plan()
        existing["resource_changes"] = [item for item in existing["resource_changes"]
                                        if item["type"] != "cloudflare_pages_project"]
        cases["project not created"] = existing
        for name, data in cases.items():
            with self.subTest(name):
                self.assertEqual(rollout_policy(data, PROFILE), "blocked")
                with self.assertRaisesRegex(PreviewError, "unknown material values"):
                    self.fingerprint(data)

    def test_only_the_website_hosting_stack_drops_computed_nested_unknowns(self):
        from plan_fingerprint import PreviewError

        data = creation_plan()
        data["resource_changes"] = [item for item in data["resource_changes"] if item["type"] == "cloudflare_ruleset"]
        self.assertEqual(len(self.fingerprint(data)), 64)
        for profile in ("cloudflare-zone", "github-repositories", None):
            with self.subTest(profile), self.assertRaisesRegex(PreviewError, "unknown material values"):
                self.fingerprint(data, profile)

    def test_an_unknown_configured_redirect_setting_is_blocked(self):
        from plan_policy import rollout_policy

        data = creation_plan()
        ruleset = data["resource_changes"][-1]["change"]
        ruleset["after_unknown"]["rules"][0]["action_parameters"]["from_value"] = {"preserve_query_string": True}
        self.assertEqual(rollout_policy(data, PROFILE), "blocked")

    def test_token_rotation_needs_the_delete_opt_in(self):
        from plan_policy import rollout_policy

        data = rotation_plan()
        self.assertEqual(rollout_policy(data, PROFILE), "delete")
        self.assertEqual(len(self.fingerprint(data)), 64)
        for actions in (["create", "delete"], ["delete"]):
            with self.subTest(actions=actions):
                deleted = rotation_plan()
                token = deleted["resource_changes"][0]
                token["change"]["actions"] = actions
                if actions == ["delete"]:
                    token["change"].update(after=None, after_sensitive=False, after_unknown={})
                    del deleted["resource_changes"][1]
                self.assertEqual(rollout_policy(deleted, PROFILE), "delete")

    def test_rotation_by_a_new_token_address_needs_the_delete_opt_in(self):
        from plan_policy import rollout_policy

        data = rotation_plan()
        old, secret = data["resource_changes"]
        new = copy.deepcopy(old)
        new["address"], new["name"] = "cloudflare_account_token.pages_deploy_2", "pages_deploy_2"
        new["change"].update(actions=["create"], before=None, before_sensitive=False)
        old["change"].update(actions=["delete"], after=None, after_sensitive=False, after_unknown={})
        data["resource_changes"] = [old, new, secret]
        data["configuration"]["root_module"]["resources"].append({
            "address": new["address"], "expressions": {field: {"constant_value": "fixture"}
                                                       for field in ("account_id", "name", "policies")},
        })
        secret_configuration = data["configuration"]["root_module"]["resources"][-2]
        self.assertEqual(secret_configuration["address"], secret["address"])
        secret_configuration["expressions"]["value"] = {"references": [
            "cloudflare_account_token.pages_deploy_2.value", "cloudflare_account_token.pages_deploy_2",
        ]}
        self.assertEqual(rollout_policy(data, PROFILE), "delete")
        self.assertEqual(len(self.fingerprint(data)), 64)

    def test_an_unknown_secret_value_from_anything_but_a_new_token_is_blocked(self):
        from plan_fingerprint import PreviewError
        from plan_policy import rollout_policy

        cases = {}
        other = creation_plan()
        expressions = other["configuration"]["root_module"]["resources"][-1]["expressions"]
        expressions["value"] = {"references": ["terraform_data.elsewhere.output", "terraform_data.elsewhere"]}
        cases["other source"] = other
        mixed = creation_plan()
        expressions = mixed["configuration"]["root_module"]["resources"][-1]["expressions"]
        expressions["value"] = {"references": [*TOKEN_REFERENCES["references"], "var.suffix"]}
        cases["mixed source"] = mixed
        whole = creation_plan()
        expressions = whole["configuration"]["root_module"]["resources"][-1]["expressions"]
        expressions["value"] = {"references": ["cloudflare_account_token.pages_deploy"]}
        cases["whole token object"] = whole
        existing = creation_plan()
        existing["resource_changes"] = [item for item in existing["resource_changes"]
                                        if item["type"] != "cloudflare_account_token"]
        cases["token not created"] = existing
        for name, data in cases.items():
            with self.subTest(name):
                self.assertEqual(rollout_policy(data, PROFILE), "blocked")
                with self.assertRaisesRegex(PreviewError, "unknown material values"):
                    self.fingerprint(data)

    def test_resources_outside_the_ownership_boundary_are_blocked(self):
        from plan_policy import rollout_policy

        for address, after in (
            ("cloudflare_zone_setting.ssl", {"setting_id": "ssl", "value": "flexible"}),
            ("cloudflare_zone_dnssec.zone", {"status": "disabled"}),
            ("github_repository.website", {"name": "website", "visibility": "private"}),
            ("github_actions_secret.token", {"repository": REPOSITORY, "secret_name": "OTHER"}),
            ("cloudflare_api_token.user_owned", {"name": "user token"}),
        ):
            with self.subTest(address):
                data = creation_plan()
                data["resource_changes"].append(resource(address, ["create"], None, after))
                self.assertEqual(rollout_policy(data, PROFILE), "blocked")


    def test_owned_resource_types_with_another_stacks_values_are_blocked(self):
        from plan_policy import rollout_policy

        record = {"zone_id": ZONE, "proxied": False, "ttl": 1}
        ruleset = {"zone_id": ZONE, "kind": "zone", "phase": "http_request_dynamic_redirect", "name": "x"}
        environment = {"repository": REPOSITORY, "environment": "production"}
        for name, address, actions, values in (
            ("the zone stack's SPF record", "cloudflare_dns_record.spf", ["create"],
             {**record, "name": APEX, "type": "TXT", "content": '"v=spf1 -all"'}),
            ("a deleted DMARC record", "cloudflare_dns_record.dmarc", ["delete"],
             {**record, "name": f"_dmarc.{APEX}", "type": "TXT", "content": '"v=DMARC1; p=reject;"'}),
            ("another host", "cloudflare_dns_record.mail", ["create"],
             {**record, "name": f"mail.{APEX}", "type": "A", "content": "192.0.2.2"}),
            ("a ruleset on another zone", "cloudflare_ruleset.other", ["create"], {**ruleset, "zone_id": "f" * 32}),
            ("a ruleset in another phase", "cloudflare_ruleset.waf", ["create"],
             {**ruleset, "phase": "http_request_firewall_custom"}),
            ("an account ruleset", "cloudflare_ruleset.account", ["create"],
             {**ruleset, "kind": "root", "zone_id": None, "account_id": ACCOUNT}),
            ("another Pages project", "cloudflare_pages_project.other", ["create"],
             {"account_id": ACCOUNT, "name": "other", "production_branch": "main"}),
            ("a domain on another project", "cloudflare_pages_domain.other", ["create"],
             {"account_id": ACCOUNT, "project_name": "other", "name": f"blog.{APEX}"}),
            ("a token on another account", "cloudflare_account_token.other", ["create"],
             {**token_values(), "account_id": "e" * 32}),
            ("an environment in another repository", "github_repository_environment.other", ["create"],
             {**environment, "repository": "infrastructure"}),
            ("another environment", "github_repository_environment.staging", ["create"],
             {**environment, "environment": "staging"}),
            ("a deployment policy elsewhere", "github_repository_environment_deployment_policy.other", ["create"],
             {**environment, "repository": "infrastructure", "branch_pattern": "main"}),
            ("a secret in another repository", "github_actions_environment_secret.other", ["create"],
             {**secret_values("OTHER", "fixture"), "repository": "infrastructure"}),
            ("a secret in another environment", "github_actions_environment_secret.staging", ["delete"],
             {**secret_values("OTHER", "fixture"), "environment": "staging"}),
        ):
            with self.subTest(name):
                data = creation_plan()
                before, after = (values, None) if actions == ["delete"] else (None, values)
                data["resource_changes"].append(resource(address, actions, before, after))
                self.assertEqual(rollout_policy(data, PROFILE), "blocked")

    def test_moving_an_owned_record_outside_the_boundary_is_blocked(self):
        from plan_policy import rollout_policy

        data = creation_plan()
        www = next(item for item in data["resource_changes"] if item["address"] == "cloudflare_dns_record.www")
        after = www["change"]["after"]
        www["change"].update(actions=["update"], before=copy.deepcopy(after), after_unknown={})
        after["name"] = f"mail.{APEX}"
        self.assertEqual(rollout_policy(data, PROFILE), "blocked")


class WebsiteRecordOwnershipTest(unittest.TestCase):
    def test_website_hosts_may_be_a_pages_cname_or_the_redirect_placeholder_only(self):
        sys.path.insert(0, str(RENDERER.parent))
        from stack_profiles import website_record

        for name, values, expected in (
            ("www CNAME", {"name": f"www.{APEX}", "type": "CNAME", "content": "x.pages.dev"}, True),
            ("apex CNAME", {"name": APEX, "type": "CNAME", "content": "x.pages.dev"}, True),
            ("apex placeholder", {"name": APEX, "type": "A", "content": "192.0.2.1"}, True),
            ("www placeholder", {"name": f"www.{APEX}", "type": "A", "content": "192.0.2.1"}, True),
            ("apex A elsewhere", {"name": APEX, "type": "A", "content": "203.0.113.9"}, False),
            ("apex TXT", {"name": APEX, "type": "TXT", "content": "v=spf1 -all"}, False),
            ("apex MX", {"name": APEX, "type": "MX", "content": "."}, False),
            ("another host", {"name": f"mail.{APEX}", "type": "CNAME", "content": "x.pages.dev"}, False),
        ):
            with self.subTest(name):
                self.assertEqual(website_record(values, None), expected)


class HostingReviewedApplyTest(unittest.TestCase):
    def setUp(self):
        registered_stacks(self, {**REGISTRY, WEBSITE_STACK: WEBSITE_ENTRY})

    def saved_plan(self, data):
        from post_merge_plan import write_artifact

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        private = Path(directory.name)
        (private / "plan.json").write_text(json.dumps(data))
        (private / "plan.tfplan").write_text('{"encryption_version":"v0","encrypted_data":"fixture"}')
        artifact = private / "artifact"
        env = {
            "STACK_ID": WEBSITE_STACK, "STATE_IDENTITY": WEBSITE_ENTRY["state_identity"],
            "GITHUB_REPOSITORY": "test/repo", "GITHUB_SHA": "a" * 40, "GITHUB_RUN_ID": "2",
            "GITHUB_RUN_ATTEMPT": "1", "GITHUB_OUTPUT": str(private / "output"),
            "TF_VAR_shared_state_passphrase": "fixture-passphrase",
        }
        with patch.dict("os.environ", env), redirect_stdout(io.StringIO()) as summary:
            write_artifact(private, artifact, "saved plan")
        for secret in SECRETS:
            self.assertNotIn(secret, summary.getvalue())
        provenance = json.loads((artifact / "provenance.json").read_text())
        return provenance["policy"], (artifact / "plan.tfplan").exists(), summary.getvalue()

    def test_saved_plan_packages_creates_and_rotation_and_explains_the_opt_in(self):
        policy, packaged, summary = self.saved_plan(creation_plan())
        self.assertEqual((policy, packaged), ("routine", True))
        self.assertIn("Direct Upload (no Git source)", summary)

        policy, packaged, summary = self.saved_plan(rotation_plan())
        self.assertEqual((policy, packaged), ("delete", True))
        self.assertIn("**Replace**", summary)
        self.assertIn("requires the exact delete opt-in in the matching PR", summary)

    def test_saved_plan_outside_the_boundary_is_blocked_with_the_hosting_reason(self):
        from plan_policy import HOSTING_APPLY_BLOCK

        data = creation_plan()
        data["resource_changes"].append(resource("cloudflare_zone_setting.ssl", ["create"], None, {"value": "off"}))
        policy, packaged, summary = self.saved_plan(data)
        self.assertEqual((policy, packaged), ("blocked", False))
        self.assertIn(HOSTING_APPLY_BLOCK, summary)

    def test_deletes_apply_only_after_a_reviewed_merge(self):
        from deployment import DeploymentError, check_policy

        with patch.dict("os.environ", {"STACK_ID": WEBSITE_STACK, "GITHUB_EVENT_NAME": "push"}):
            check_policy("routine")
            check_policy("delete")
            for policy in ("repository-risk", "blocked", "no-changes"):
                with self.subTest(policy), self.assertRaises(DeploymentError):
                    check_policy(policy)
        with patch.dict("os.environ", {"STACK_ID": WEBSITE_STACK, "GITHUB_EVENT_NAME": "workflow_dispatch",
                                       "ALLOW_DELETE": "true", "GITHUB_RUN_ATTEMPT": "1"}):
            check_policy("routine")
            with self.assertRaisesRegex(DeploymentError, "opt-in"):
                check_policy("delete")


class HostingStackPreviewTest(test_stack_preview.RenderTests):
    """The PR preview job's sanitized result for a newly registered website hosting stack."""

    def preview(self, data):
        result, _ = self.render(WEBSITE_STACK, {**REGISTRY, WEBSITE_STACK: WEBSITE_ENTRY}, data)
        for secret in SECRETS:
            self.assertNotIn(secret, json.dumps(result))
        return result

    def test_registration_preview_lists_the_creates_without_an_opt_in(self):
        result = self.preview(creation_plan())
        self.assertEqual((result["status"], result["delete"], result["repository_risk"]), ("changes", False, False))
        self.assertRegex(result["fingerprint"], "^[a-f0-9]{64}$")
        self.assertEqual(result["summary"].count("**Create**"), 10)
        self.assertEqual(result["summary"].count("**"), 20)

    def test_token_rotation_preview_offers_the_delete_opt_in(self):
        result = self.preview(rotation_plan())
        self.assertEqual((result["delete"], result["repository_risk"]), (True, False))
        self.assertRegex(result["fingerprint"], "^[a-f0-9]{64}$")

    def test_blocked_preview_says_why(self):
        from plan_policy import HOSTING_APPLY_BLOCK

        data = creation_plan()
        data["resource_changes"].append(resource("github_repository.website", ["create"], None, {"name": "x"}))
        result = self.preview(data)
        self.assertFalse(result["delete"])
        self.assertIn(HOSTING_APPLY_BLOCK, result["summary"])

    # Inherited tests cover the zone and new-stack cases in test_stack_preview.
    test_new_stack_renders_with_its_test_merge_state_identity = None
    test_existing_stack_renders_with_mains_state_identity = None


class RedirectConfigurationTest(unittest.TestCase):
    def test_redirect_rules_are_a_constant_so_computed_rule_fields_can_be_told_apart(self):
        # A reference anywhere in the rules makes the plan drop their constant value. The policy then cannot
        # tell provider-computed rule fields such as logging from configured ones, and blocks the apply.
        config = (RENDERER.parents[1] / "stacks/website/example.com/redirect.tf").read_text()
        rules = config[config.index("rules = ["):]
        self.assertNotIn("${", rules)
        self.assertNotRegex(rules, r"\b(var|local|data)\.")


if __name__ == "__main__":
    unittest.main()
