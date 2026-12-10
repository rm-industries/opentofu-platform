"""The organization settings stack: rollout policy and preview rendering of github_organization_settings."""

import json
from pathlib import Path
import re
import tempfile
import unittest

import registry_fixture  # noqa: F401  Puts the CI modules on the import path.
from plan_policy import rollout_policy
from plan_rendering import render


PROFILE = "github-repositories"
DEFAULTS = (
    "dependency_graph_enabled_for_new_repositories",
    "dependabot_alerts_enabled_for_new_repositories",
    "dependabot_security_updates_enabled_for_new_repositories",
)
# The organization as imported: every new-repository default off.
SETTINGS = {
    "id": "123456789", "billing_email": "billing@example.com", "name": "Example Org",
    "description": "", "default_repository_permission": "read", "has_organization_projects": True,
    "has_repository_projects": True, "members_can_create_repositories": True,
    "members_can_fork_private_repositories": False, "web_commit_signoff_required": False,
    "advanced_security_enabled_for_new_repositories": False,
    "secret_scanning_enabled_for_new_repositories": False,
    "secret_scanning_push_protection_enabled_for_new_repositories": False,
    **{field: False for field in DEFAULTS},
}
ENABLED = {**SETTINGS, **{field: True for field in DEFAULTS}}


def organization_plan(actions, before, after):
    return {
        "format_version": "1.2", "terraform_version": "1.13.11", "errored": False, "complete": True,
        "resource_changes": [{
            "address": "github_organization_settings.this", "mode": "managed",
            "type": "github_organization_settings", "provider_name": "registry.opentofu.org/integrations/github",
            "change": {
                "actions": actions, "before": before, "after": after, "after_unknown": {},
                "before_sensitive": {}, "after_sensitive": {},
            },
        }],
    }


def preview(data):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory, "plan.json")
        path.write_text(json.dumps(data))
        return render(str(path), "preview", PROFILE)


class OrganizationSettingsPolicyTest(unittest.TestCase):
    def test_turning_on_new_repository_defaults_is_routine(self):
        self.assertEqual(rollout_policy(organization_plan(["update"], SETTINGS, ENABLED), PROFILE), "routine")
        for field in DEFAULTS:
            with self.subTest(field=field):
                after = {**SETTINGS, field: True}
                self.assertEqual(rollout_policy(organization_plan(["update"], SETTINGS, after), PROFILE), "routine")

    def test_turning_off_any_new_repository_security_default_needs_the_repository_risk_opt_in(self):
        fields = DEFAULTS + (
            "advanced_security_enabled_for_new_repositories", "secret_scanning_enabled_for_new_repositories",
            "secret_scanning_push_protection_enabled_for_new_repositories",
        )
        enabled = {**SETTINGS, **{field: True for field in fields}}
        for field in fields:
            with self.subTest(field=field):
                after = {**enabled, field: False}
                self.assertEqual(rollout_policy(organization_plan(["update"], enabled, after), PROFILE),
                                 "repository-risk")

    def test_turning_a_default_off_by_removing_it_needs_the_repository_risk_opt_in(self):
        for field in DEFAULTS:
            with self.subTest(field=field):
                after = {key: value for key, value in ENABLED.items() if key != field}
                self.assertEqual(rollout_policy(organization_plan(["update"], ENABLED, after), PROFILE),
                                 "repository-risk")
                after = {**ENABLED, field: None}
                self.assertEqual(rollout_policy(organization_plan(["update"], ENABLED, after), PROFILE),
                                 "repository-risk")

    def test_creating_the_settings_with_every_default_on_is_routine(self):
        everything_on = {**SETTINGS, **{field: True for field in SETTINGS if field.endswith("_for_new_repositories")}}
        self.assertEqual(rollout_policy(organization_plan(["create"], None, everything_on), PROFILE), "routine")

    def test_creating_the_settings_with_any_default_not_on_needs_the_repository_risk_opt_in(self):
        # The resource is a singleton: creating it overwrites the organization's live settings.
        for after in (SETTINGS, ENABLED, {**ENABLED, "dependency_graph_enabled_for_new_repositories": None}):
            with self.subTest(after=after):
                self.assertEqual(rollout_policy(organization_plan(["create"], None, after), PROFILE),
                                 "repository-risk")

    def test_deleting_or_replacing_the_settings_needs_the_repository_risk_opt_in(self):
        # Destroying the resource resets the organization's billing email, so it is never a plain delete.
        for actions, after in ((["delete"], None), (["delete", "create"], ENABLED), (["create", "delete"], ENABLED)):
            with self.subTest(actions=actions):
                self.assertEqual(rollout_policy(organization_plan(actions, ENABLED, after), PROFILE),
                                 "repository-risk")

    def test_other_organization_setting_updates_are_routine(self):
        for field, value in (("has_repository_projects", False), ("default_repository_permission", "none")):
            with self.subTest(field=field):
                after = {**SETTINGS, field: value}
                self.assertEqual(rollout_policy(organization_plan(["update"], SETTINGS, after), PROFILE), "routine")


class OrganizationSettingsPreviewTest(unittest.TestCase):
    def test_turning_on_the_defaults_lists_only_the_three_changed_fields(self):
        summary = preview(organization_plan(["update"], SETTINGS, ENABLED))
        self.assertEqual(summary, (
            "**Update** <code>&quot;github&#95;organization&#95;settings.this&quot;</code>\n"
            "- <code>&quot;dependabot&#95;alerts&#95;enabled&#95;for&#95;new&#95;repositories&quot;</code>: "
            "<code>false</code> → <code>true</code>\n"
            "- <code>&quot;dependabot&#95;security&#95;updates&#95;enabled&#95;for&#95;new&#95;repositories&quot;</code>: "
            "<code>false</code> → <code>true</code>\n"
            "- <code>&quot;dependency&#95;graph&#95;enabled&#95;for&#95;new&#95;repositories&quot;</code>: "
            "<code>false</code> → <code>true</code>\n"
        ))

    def test_the_default_permission_shows_its_values_and_the_billing_email_never_does(self):
        after = {**SETTINGS, "default_repository_permission": "none", "billing_email": "new@example.com"}
        summary = preview(organization_plan(["update"], SETTINGS, after))
        self.assertIn("- <code>&quot;default&#95;repository&#95;permission&quot;</code>: "
                      "<code>&quot;read&quot;</code> → <code>&quot;none&quot;</code>", summary)
        self.assertIn("- <code>&quot;billing&#95;email&quot;</code>: changed", summary)
        self.assertNotIn("example.com", summary)
        self.assertNotIn("has&#95;repository&#95;projects", summary)

    def test_a_sensitive_billing_email_shows_only_that_it_is_sensitive(self):
        # The billing_email variable is sensitive, so OpenTofu marks the field in after_sensitive.
        for new in ("new@example.com", SETTINGS["billing_email"]):
            with self.subTest(new=new):
                data = organization_plan(["update"], SETTINGS, {**SETTINGS, "billing_email": new,
                                                                "default_repository_permission": "none"})
                data["resource_changes"][0]["change"]["after_sensitive"] = {"billing_email": True}
                summary = preview(data)
                self.assertNotIn("example.com", summary)
                if new == SETTINGS["billing_email"]:
                    self.assertNotIn("billing", summary)
                else:
                    self.assertIn("- <code>&quot;billing&#95;email&quot;</code>: _sensitive_", summary)


class SharedProfileTextTest(unittest.TestCase):
    """The github-repositories profile serves the organization stack too, so its texts name GitHub generally."""

    def test_an_empty_plan_reports_no_github_changes(self):
        data = organization_plan(["no-op"], SETTINGS, SETTINGS)
        self.assertEqual(preview(data), "No GitHub changes.\n")

    def test_the_apply_block_covers_organization_settings(self):
        from stack_profiles import PROFILES

        reason = PROFILES[PROFILE].block_reason
        self.assertIn("organization settings", reason)
        self.assertNotIn("GitHub repository apply", reason)


class OrganizationSettingsConfigurationTest(unittest.TestCase):
    def test_the_billing_email_variable_is_sensitive(self):
        versions = (Path(__file__).resolve().parents[1] / "stacks/github/organization/versions.tf").read_text()
        block = re.search(r'variable "billing_email" \{(.*?)\n\}', versions, re.S)
        self.assertIsNotNone(block)
        self.assertRegex(block.group(1), r"\n\s*sensitive\s*=\s*true\n")


if __name__ == "__main__":
    unittest.main()
