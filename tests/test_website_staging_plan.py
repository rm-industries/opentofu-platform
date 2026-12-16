"""The website hosting stack's optional non-production deployment behind zone-level Cloudflare Access."""

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from registry_fixture import REGISTRY, ROOT, WEBSITE_ENTRY, WEBSITE_STACK, registered_stacks
from test_website_hosting_plan import (
    HostingReviewedApplyTest, ACCOUNT, APEX, CLOUDFLARE, KEY_ID, PROFILE, RENDERER, REPOSITORY, SCHEMAS, SECRET_MASK, ZONE, creation_plan,
    resource, secret_values,
)


STAGING_CONFIG = ROOT / "tests/fixtures/opentofu-client-staging.json"
HOST = f"dev.{APEX}"
PROJECT = "example-site-dev"
ENVIRONMENT = "staging"
# The only branch the environment deploys from.
BRANCH = "dev"
TOKEN = "example-site-dev CI"
# Fixture values the preview must never show.
EMAILS = ("reviewer-one@example.com", "reviewer-two@example.com")
CLIENT_SECRET = "access-client-secret-fixture"
STAGING_SEALED = "sealed-staging-deploy-token-fixture"
HIDDEN = (*EMAILS, CLIENT_SECRET, STAGING_SEALED)

APPLICATION = "cloudflare_zero_trust_access_application.staging"
ALLOW = "cloudflare_zero_trust_access_policy.staging_allow"
SERVICE = "cloudflare_zero_trust_access_policy.staging_service"
SERVICE_TOKEN = "cloudflare_zero_trust_access_service_token.staging"

# The service token's credentials, as the website's CI reads them from the environment.
ACCESS_SECRETS = {"client_id": "CF_ACCESS_CLIENT_ID", "client_secret": "CF_ACCESS_CLIENT_SECRET"}
RULE = {"email": None, "everyone": None, "service_token": None, "any_valid_service_token": None, "group": None}
ACCESS_SCHEMAS = {
    "cloudflare_zero_trust_access_application": {"block": {"attributes": {
        "id": {"computed": True}, "aud": {"computed": True}, "account_id": {"optional": True},
        "zone_id": {"optional": True}, "name": {"optional": True, "computed": True},
        "domain": {"optional": True, "computed": True}, "type": {"optional": True, "computed": True},
        "session_duration": {"optional": True, "computed": True},
        "destinations": {"optional": True, "computed": True}, "self_hosted_domains": {"optional": True, "computed": True},
        "app_launcher_visible": {"optional": True, "computed": True},
        "http_only_cookie_attribute": {"optional": True, "computed": True},
        "skip_app_launcher_login_page": {"optional": True, "computed": True},
        "policies": {"optional": True, "nested_type": {"nesting_mode": "list", "attributes": {
            "id": {"optional": True}, "precedence": {"optional": True, "computed": True},
            "decision": {"optional": True}, "name": {"optional": True},
        }}},
    }}},
    "cloudflare_zero_trust_access_policy": {"block": {"attributes": {
        "id": {"computed": True}, "account_id": {"required": True}, "name": {"required": True},
        "decision": {"required": True}, "created_at": {"computed": True}, "updated_at": {"computed": True},
        "reusable": {"computed": True}, "session_duration": {"optional": True},
        "include": {"optional": True, "computed": True, "nested_type": {"nesting_mode": "set", "attributes": {
            "email": {"optional": True, "nested_type": {"nesting_mode": "single", "attributes": {
                "email": {"required": True}}}},
            "service_token": {"optional": True, "nested_type": {"nesting_mode": "single", "attributes": {
                "token_id": {"required": True}}}},
        }}},
        "exclude": {"optional": True, "computed": True}, "require": {"optional": True, "computed": True},
    }}},
    "cloudflare_zero_trust_access_service_token": {"block": {"attributes": {
        "id": {"computed": True}, "account_id": {"optional": True}, "zone_id": {"optional": True},
        "name": {"required": True}, "client_id": {"computed": True},
        "client_secret": {"computed": True, "sensitive": True},
        "client_secret_version": {"optional": True, "computed": True},
        "duration": {"optional": True, "computed": True}, "enabled": {"optional": True, "computed": True},
        "expires_at": {"computed": True}, "leak_report_url": {"computed": True},
        "leak_reported_at": {"computed": True}, "leak_reporter": {"computed": True},
    }}},
}
STAGING_SCHEMAS = copy.deepcopy(SCHEMAS)
STAGING_SCHEMAS[CLOUDFLARE]["resource_schemas"].update(ACCESS_SCHEMAS)


def constant(*fields):
    return {field: {"constant_value": "fixture"} for field in fields}


def references(*addresses):
    """An expression referencing each attribute address and its resource."""
    return {"references": [item for address in addresses for item in (address, address.rsplit(".", 1)[0])]}


STAGING_ENVIRONMENT = references("github_repository_environment.staging.repository")
STAGING_CONFIGURATION = {
    "cloudflare_pages_project.staging": constant("account_id", "name", "production_branch"),
    "cloudflare_pages_domain.staging": constant("account_id", "project_name", "name"),
    "cloudflare_dns_record.staging": {
        **constant("zone_id", "name", "type", "proxied", "ttl", "comment"),
        "content": references("cloudflare_pages_project.staging.subdomain"),
    },
    "github_repository_environment.staging": constant("repository", "environment", "deployment_branch_policy"),
    "github_repository_environment_deployment_policy.staging": {
        "repository": STAGING_ENVIRONMENT, "environment": STAGING_ENVIRONMENT, **constant("branch_pattern")},
    "github_actions_environment_secret.staging_cloudflare_account_id": {
        "repository": STAGING_ENVIRONMENT, "environment": STAGING_ENVIRONMENT, **constant("secret_name", "value")},
    "github_actions_environment_secret.staging_cloudflare_api_token": {
        "repository": STAGING_ENVIRONMENT, "environment": STAGING_ENVIRONMENT,
        **constant("secret_name", "value_encrypted", "key_id")},
    **{f"github_actions_environment_secret.staging_access_{attribute}": {
        "repository": STAGING_ENVIRONMENT, "environment": STAGING_ENVIRONMENT, **constant("secret_name"),
        "value": references(f"{SERVICE_TOKEN}.{attribute}")} for attribute in ("client_id", "client_secret")},
    SERVICE_TOKEN: constant("zone_id", "name"),
    ALLOW: {**constant("account_id", "name", "decision"), "include": {"references": ["var.access_emails"]}},
    SERVICE: {**constant("account_id", "name", "decision"), "include": references(f"{SERVICE_TOKEN}.id")},
    APPLICATION: {**constant("zone_id", "name", "type", "domain", "session_duration"),
                  "policies": references(f"{ALLOW}.id", f"{SERVICE}.id")},
}


def application_values(policies=None, **values):
    return {"zone_id": ZONE, "account_id": None, "name": "example-site-dev", "type": "self_hosted",
            "domain": HOST, "session_duration": "24h",
            "policies": [{"precedence": 1}, {"precedence": 2}] if policies is None else policies, **values}


def allow_values(**values):
    return {"account_id": ACCOUNT, "name": "example-site-dev reviewers", "decision": "allow",
            "session_duration": None,
            "include": [{**RULE, "email": {"email": email}} for email in EMAILS], **values}


def service_values(token_id=None, **values):
    return {"account_id": ACCOUNT, "name": "example-site-dev CI", "decision": "non_identity",
            "session_duration": None,
            "include": [{**RULE, "service_token": {} if token_id is None else {"token_id": token_id}}], **values}


def token_values(**values):
    return {"zone_id": ZONE, "account_id": None, "name": TOKEN, **values}


def staging_resources():
    """Every resource the non-production deployment adds, as its registration PR creates them."""
    return [
        resource("cloudflare_pages_project.staging", ["create"], None,
                 {"account_id": ACCOUNT, "name": PROJECT, "production_branch": BRANCH, "source": None},
                 {"id": True, "subdomain": True, "created_on": True, "domains": True, "build_config": True,
                  "deployment_configs": True}),
        resource("cloudflare_dns_record.staging", ["create"], None,
                 {"zone_id": ZONE, "name": HOST, "type": "CNAME", "proxied": True, "ttl": 1,
                  "comment": "Website: the non-production Pages project, behind Access", "priority": None,
                  "data": None, "private_routing": None},
                 {"content": True, "id": True, "created_on": True, "modified_on": True, "meta": True,
                  "proxiable": True, "settings": True, "tags": True, "comment_modified_on": True,
                  "tags_modified_on": True}),
        resource("cloudflare_pages_domain.staging", ["create"], None,
                 {"account_id": ACCOUNT, "project_name": PROJECT, "name": HOST},
                 {"id": True, "domain_id": True, "status": True, "created_on": True, "certificate_authority": True,
                  "zone_tag": True, "validation_data": True, "verification_data": True}),
        resource("github_repository_environment.staging", ["create"], None,
                 {"repository": REPOSITORY, "environment": ENVIRONMENT, "wait_timer": 0, "can_admins_bypass": True,
                  "prevent_self_review": False, "reviewers": [],
                  "deployment_branch_policy": [{"protected_branches": False, "custom_branch_policies": True}]},
                 {"id": True, "repository_id": True}),
        resource("github_repository_environment_deployment_policy.staging", ["create"], None,
                 {"repository": REPOSITORY, "environment": ENVIRONMENT, "branch_pattern": BRANCH,
                  "tag_pattern": None},
                 {"id": True, "policy_id": True, "repository_id": True}),
        resource("github_actions_environment_secret.staging_cloudflare_account_id", ["create"], None,
                 {**secret_values("CLOUDFLARE_ACCOUNT_ID", ACCOUNT), "environment": ENVIRONMENT},
                 {"id": True, "key_id": True, "created_at": True, "updated_at": True, "remote_updated_at": True,
                  "repository_id": True},
                 after_sensitive=SECRET_MASK),
        resource("github_actions_environment_secret.staging_cloudflare_api_token", ["create"], None,
                 {**secret_values("CLOUDFLARE_API_TOKEN", sealed=STAGING_SEALED), "environment": ENVIRONMENT},
                 {"id": True, "created_at": True, "updated_at": True, "remote_updated_at": True,
                  "repository_id": True},
                 after_sensitive=SECRET_MASK),
        *(resource(f"github_actions_environment_secret.staging_access_{attribute}", ["create"], None,
                   {**secret_values(name), "environment": ENVIRONMENT},
                   {"id": True, "key_id": True, "value": True, "created_at": True, "updated_at": True,
                    "remote_updated_at": True, "repository_id": True},
                   after_sensitive=SECRET_MASK)
          for attribute, name in ACCESS_SECRETS.items()),
        resource(SERVICE_TOKEN, ["create"], None, token_values(),
                 {"id": True, "client_id": True, "client_secret": True, "client_secret_version": True,
                  "duration": True, "enabled": True, "expires_at": True, "leak_report_url": True,
                  "leak_reported_at": True, "leak_reporter": True},
                 after_sensitive={"client_secret": True}),
        resource(ALLOW, ["create"], None, allow_values(),
                 {"id": True, "created_at": True, "updated_at": True, "reusable": True, "exclude": True,
                  "require": True},
                 after_sensitive={"include": True}),
        resource(SERVICE, ["create"], None, service_values(),
                 {"id": True, "created_at": True, "updated_at": True, "reusable": True, "exclude": True,
                  "require": True, "include": [{"service_token": {"token_id": True}}]}),
        resource(APPLICATION, ["create"], None, application_values(),
                 {"id": True, "aud": True, "destinations": True, "self_hosted_domains": True,
                  "app_launcher_visible": True, "http_only_cookie_attribute": True,
                  "skip_app_launcher_login_page": True, "policies": [{"id": True}, {"id": True}]}),
    ]


def staging_plan(include_production=True):
    """The registration plan of a stack with the non-production deployment: production too, unless left out."""
    data = creation_plan()
    if not include_production:
        data["resource_changes"] = []
    data["resource_changes"] += staging_resources()
    data["configuration"]["root_module"]["resources"] += [
        {"address": address, "expressions": copy.deepcopy(expressions)}
        for address, expressions in STAGING_CONFIGURATION.items()
    ]
    data["_provider_schemas"] = STAGING_SCHEMAS
    data["variables"]["access_emails"] = {"value": list(EMAILS)}
    return data


def change(data, address):
    return next(item for item in data["resource_changes"] if item["address"] == address)


def configured(data, address):
    return next(item for item in data["configuration"]["root_module"]["resources"] if item["address"] == address)


def as_update(item, **after):
    """Turn a create into an in-place update of the same values, with the given planned values changed."""
    values = item["change"]["after"]
    item["change"].update(actions=["update"], before=copy.deepcopy(values), after={**values, **after},
                          after_unknown={}, before_sensitive=item["change"]["after_sensitive"])
    return item


def use_config(test, path):
    patcher = patch.dict(os.environ, {"OPENTOFU_CLIENT_CONFIG": str(path)})
    patcher.start()
    test.addCleanup(patcher.stop)


def code(text):
    """A string as the preview shows it in a code span."""
    return "<code>&quot;" + text.replace("_", "&#95;").replace("@", "&#64;") + "&quot;</code>"


class StagingPreviewTest(unittest.TestCase):
    def setUp(self):
        use_config(self, STAGING_CONFIG)

    def render(self, data):
        with tempfile.TemporaryDirectory() as directory:
            plan = Path(directory, "plan.json")
            plan.write_text(json.dumps(data))
            result = subprocess.run([sys.executable, RENDERER, str(plan), "preview", PROFILE],
                                    capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        for hidden in HIDDEN:
            self.assertNotIn(hidden, result.stdout + result.stderr)
        self.assertNotIn("example.com&#64;", result.stdout)
        return result.stdout

    def section(self, output, address):
        start = output.index(code(address))
        following = output.find("\n**", start)
        return output[start:] if following == -1 else output[start:following]

    def test_the_application_shows_its_host_zone_and_the_policies_it_waits_for(self):
        application = self.section(self.render(staging_plan()), APPLICATION)
        self.assertIn(f"| domain | — | {code(HOST)} |", application)
        self.assertIn(f"| type | — | {code('self_hosted')} |", application)
        self.assertIn(f"| zone_id | — | {code(ZONE)} |", application)
        self.assertIn(
            "| policies | — | _known after apply_ ← <code>cloudflare&#95;zero&#95;trust&#95;access&#95;policy."
            "staging&#95;allow.id, cloudflare&#95;zero&#95;trust&#95;access&#95;policy.staging&#95;service.id</code> |",
            application,
        )

    def test_the_allow_policy_shows_its_decision_and_hides_its_emails(self):
        output = self.render(staging_plan())
        allow = self.section(output, ALLOW)
        self.assertIn(f"| decision | — | {code('allow')} |", allow)
        self.assertIn("| include | — | _sensitive_ |", allow)
        # Even unmarked, an email list shows only how many addresses it holds.
        unmarked = staging_plan()
        change(unmarked, ALLOW)["change"]["after_sensitive"] = {}
        allow = self.section(self.render(unmarked), ALLOW)
        self.assertIn("| include | — | 2 emails |", allow)

    def test_the_service_auth_policy_shows_the_token_it_waits_for(self):
        service = self.section(self.render(staging_plan()), SERVICE)
        self.assertIn(f"| decision | — | {code('non_identity')} |", service)
        self.assertIn(
            "| include | — | _known after apply_ ← <code>cloudflare&#95;zero&#95;trust&#95;access&#95;service&#95;"
            "token.staging.id</code> |", service,
        )

    def test_the_service_token_shows_its_name_and_never_its_secret(self):
        data = staging_plan()
        token = self.section(self.render(data), SERVICE_TOKEN)
        self.assertIn(f"| name | — | {code(TOKEN)} |", token)
        self.assertIn(f"| zone_id | — | {code(ZONE)} |", token)
        self.assertIn("| client_secret | — | _sensitive (known after apply)_ |", token)
        # A rotated secret, even unmarked, shows only that it changed.
        item = as_update(change(data, SERVICE_TOKEN), client_secret=CLIENT_SECRET + "-new", client_id="id")
        item["change"]["before"].update(client_secret=CLIENT_SECRET, client_id="id")
        item["change"].update(before_sensitive={}, after_sensitive={})
        data["resource_changes"] = [item]
        self.assertIn("| client_secret | _sensitive_ | _sensitive (changed)_ |", self.render(data))


    def test_the_access_credential_secrets_show_the_token_attribute_they_wait_for(self):
        output = self.render(staging_plan())
        for attribute, name in ACCESS_SECRETS.items():
            with self.subTest(name):
                secret = self.section(output, f"github_actions_environment_secret.staging_access_{attribute}")
                self.assertIn(f"| secret_name | — | {code(name)} |", secret)
                self.assertIn(
                    "| value | — | _sensitive (known after apply)_ ← <code>cloudflare&#95;zero&#95;trust&#95;access&#95;"
                    f"service&#95;token.staging.{attribute.replace('_', '&#95;')}</code> |", secret,
                )


class StagingPolicyTest(unittest.TestCase):
    def setUp(self):
        registered_stacks(self, {**REGISTRY, WEBSITE_STACK: WEBSITE_ENTRY})
        use_config(self, STAGING_CONFIG)

    def policy(self, data):
        from plan_policy import rollout_policy

        return rollout_policy(data, PROFILE)

    def fingerprint(self, data):
        from plan_fingerprint import fingerprint

        with tempfile.TemporaryDirectory() as directory:
            filename = Path(directory, "plan.json")
            filename.write_text(json.dumps(data))
            return fingerprint(filename, WEBSITE_ENTRY["state_identity"], "fixture-key", PROFILE)

    def test_the_non_production_deployment_is_a_routine_comparable_create(self):
        for include_production in (True, False):
            with self.subTest(include_production=include_production):
                data = staging_plan(include_production)
                self.assertEqual(self.policy(data), "routine")
                self.assertRegex(self.fingerprint(data), "^[a-f0-9]{64}$")

    def test_without_a_non_production_deployment_its_resources_are_blocked(self):
        use_config(self, ROOT / "tests/fixtures/opentofu-client.json")
        for item in staging_resources():
            with self.subTest(item["address"]):
                data = creation_plan()
                data["resource_changes"].append(item)
                data["_provider_schemas"] = STAGING_SCHEMAS
                self.assertEqual(self.policy(data), "blocked")

    def test_access_updates_are_routine_and_deletes_need_the_delete_opt_in(self):
        data = staging_plan()
        for address in (APPLICATION, ALLOW, SERVICE):
            as_update(change(data, address))
        change(data, APPLICATION)["change"]["after"]["policies"] = [
            {"id": "allow-id", "precedence": 1}, {"id": "service-id", "precedence": 2}]
        change(data, APPLICATION)["change"]["before"]["policies"] = copy.deepcopy(
            change(data, APPLICATION)["change"]["after"]["policies"])
        change(data, APPLICATION)["change"]["after"]["session_duration"] = "12h"
        change(data, SERVICE)["change"]["after"] = service_values("token-id")
        change(data, SERVICE)["change"]["before"] = service_values("token-id")
        updates = {APPLICATION, ALLOW, SERVICE}
        data["resource_changes"] = [item for item in data["resource_changes"] if item["address"] in updates]
        self.assertEqual(self.policy(data), "routine")
        for address in (APPLICATION, ALLOW, SERVICE):
            with self.subTest(delete=address):
                deleted = copy.deepcopy(data)
                item = change(deleted, address)
                item["change"].update(actions=["delete"], after=None, after_unknown={}, after_sensitive=False)
                self.assertEqual(self.policy(deleted), "delete")

    def test_access_and_hosting_outside_the_configured_host_are_blocked(self):
        cases = {}

        def case(label, address, **after):
            data = staging_plan()
            change(data, address)["change"]["after"].update(after)
            cases[label] = data

        case("an application on another zone", APPLICATION, zone_id="f" * 32)
        case("an account-level application", APPLICATION, zone_id=None, account_id=ACCOUNT)
        case("an application on another host", APPLICATION, domain=f"other.{APEX}")
        case("an application on the production host", APPLICATION, domain=f"www.{APEX}")
        case("an application of another type", APPLICATION, type="ssh")
        case("an application with another destination", APPLICATION,
             destinations=[{"type": "public", "uri": f"www.{APEX}"}])
        case("a service token on another zone", SERVICE_TOKEN, zone_id="f" * 32)
        case("an account-level service token", SERVICE_TOKEN, zone_id=None, account_id=ACCOUNT)
        case("a policy on another account", ALLOW, account_id="e" * 32)
        case("an allow policy letting everyone in", ALLOW, include=[{**RULE, "everyone": {}}])
        case("an allow policy for any service token", ALLOW, include=[{**RULE, "any_valid_service_token": {}}])
        case("a service-auth policy for any service token", SERVICE,
             include=[{**RULE, "any_valid_service_token": {}}])
        case("a bypass policy", ALLOW, decision="bypass")
        case("a third Pages project", "cloudflare_pages_project.staging", name="example-site-preview")
        case("a domain on another host", "cloudflare_pages_domain.staging", name=f"other.{APEX}")
        case("a record for another host", "cloudflare_dns_record.staging", name=f"other.{APEX}")
        case("an unproxied record", "cloudflare_dns_record.staging", proxied=False)
        case("an environment with another name", "github_repository_environment.staging", environment="preview")
        case("a deployment policy elsewhere", "github_repository_environment_deployment_policy.staging",
             environment="preview")
        case("a secret in another environment", "github_actions_environment_secret.staging_cloudflare_api_token",
             environment="preview")
        for name, data in cases.items():
            with self.subTest(name):
                self.assertEqual(self.policy(data), "blocked")

    def test_only_the_access_credential_secrets_may_wait_for_the_service_token(self):
        from plan_fingerprint import PreviewError

        cases = {}

        def case(label, attribute, **after):
            data = staging_plan()
            change(data, f"github_actions_environment_secret.staging_access_{attribute}")["change"]["after"].update(after)
            cases[label] = data

        case("the client ID in another secret name", "client_id", secret_name="OTHER")
        case("the secret under the client ID's name", "client_secret", secret_name="CF_ACCESS_CLIENT_ID")
        case("the secret in the production environment", "client_secret", environment="production")
        other = staging_plan()
        configured(other, "github_actions_environment_secret.staging_access_client_id")["expressions"]["value"] = (
            references(f"{SERVICE_TOKEN}.client_secret"))
        cases["the client ID's secret holding the client secret"] = other
        for label, data in cases.items():
            with self.subTest(label):
                self.assertEqual(self.policy(data), "blocked")
                with self.assertRaisesRegex(PreviewError, "unknown material values"):
                    self.fingerprint(data)

    def test_a_policy_attached_to_another_application_is_blocked(self):
        for policy in (ALLOW, SERVICE):
            with self.subTest(policy):
                data = staging_plan()
                other = copy.deepcopy(change(data, APPLICATION))
                other["address"], other["name"] = "cloudflare_zero_trust_access_application.other", "other"
                other["change"]["after"]["domain"] = f"other.{APEX}"
                other["change"]["after"]["policies"] = [{"precedence": 1}]
                other["change"]["after_unknown"]["policies"] = [{"id": True}]
                data["resource_changes"].append(other)
                data["configuration"]["root_module"]["resources"].append({
                    "address": other["address"],
                    "expressions": {**constant("zone_id", "name", "type", "domain"),
                                    "policies": references(f"{policy}.id")},
                })
                self.assertEqual(self.policy(data), "blocked")

    def test_a_policy_no_application_uses_is_blocked(self):
        data = staging_plan()
        configured(data, APPLICATION)["expressions"]["policies"] = references(f"{ALLOW}.id")
        change(data, APPLICATION)["change"]["after"]["policies"] = [{"precedence": 1}]
        change(data, APPLICATION)["change"]["after_unknown"]["policies"] = [{"id": True}]
        self.assertEqual(self.policy(data), "blocked")

    def test_the_application_may_use_only_the_stacks_own_policies(self):
        cases = {}
        literal = staging_plan()
        change(literal, APPLICATION)["change"]["after"]["policies"].append({"id": "f" * 32, "precedence": 3})
        cases["a policy ID written in the configuration"] = literal
        external = staging_plan()
        configured(external, APPLICATION)["expressions"]["policies"] = references(
            f"{ALLOW}.id", f"{SERVICE}.id", "data.cloudflare_zero_trust_access_policy.everyone.id")
        change(external, APPLICATION)["change"]["after"]["policies"].append({"precedence": 3})
        change(external, APPLICATION)["change"]["after_unknown"]["policies"].append({"id": True})
        cases["a policy read from elsewhere"] = external
        open_policy = staging_plan()
        noop = as_update(change(open_policy, ALLOW), include=[{**RULE, "everyone": {}}])
        noop["change"].update(actions=["no-op"], before=copy.deepcopy(noop["change"]["after"]))
        cases["an unchanged policy that lets everyone in"] = open_policy
        for name, data in cases.items():
            with self.subTest(name):
                self.assertEqual(self.policy(data), "blocked")


class StagingReviewedApplyTest(unittest.TestCase):
    """The post-merge apply packages the non-production deployment's plans as it does the other hosting plans."""

    saved_plan = HostingReviewedApplyTest.saved_plan

    def setUp(self):
        registered_stacks(self, {**REGISTRY, WEBSITE_STACK: WEBSITE_ENTRY})
        use_config(self, STAGING_CONFIG)

    def test_the_creates_package_as_routine_and_a_deleted_gate_needs_the_delete_opt_in(self):
        policy, packaged, summary = self.saved_plan(staging_plan())
        self.assertEqual((policy, packaged), ("routine", True))
        self.assertIn(f"| domain | — | {code(HOST)} |", summary)
        for hidden in HIDDEN:
            self.assertNotIn(hidden, summary)
        data = staging_plan()
        application = change(data, APPLICATION)
        application["change"].update(actions=["delete"], before=application_values(
            [{"id": "allow-id", "precedence": 1}, {"id": "service-id", "precedence": 2}]),
            after=None, after_unknown={}, after_sensitive=False)
        data["resource_changes"] = [application]
        data["configuration"]["root_module"]["resources"] = [
            item for item in data["configuration"]["root_module"]["resources"] if item["address"] != APPLICATION]
        policy, packaged, summary = self.saved_plan(data)
        self.assertEqual((policy, packaged), ("delete", True))
        self.assertIn("requires the exact delete opt-in in the matching PR", summary)


if __name__ == "__main__":
    unittest.main()
