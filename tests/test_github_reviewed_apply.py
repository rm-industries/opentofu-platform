from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from registry_fixture import REPOSITORIES_STACK, registered_stacks
from deployment import DeploymentError, check_policy
from plan_policy import rollout_policy
from post_merge_plan import write_artifact
from plan_fingerprint import fingerprint
from plan_rendering import PreviewError


STACK = REPOSITORIES_STACK
PROFILE = "github-repositories"


def plan(actions, before, after):
    return {
        "format_version": "1.2", "terraform_version": "1.13.11", "errored": False,
        "resource_changes": [{
            "address": "github_repository.infrastructure",
            "mode": "managed", "type": "github_repository",
            "provider_name": "registry.opentofu.org/integrations/github",
            "change": {
                "actions": actions, "before": before, "after": after, "after_unknown": {},
                "before_sensitive": {}, "after_sensitive": {},
            },
        }],
    }


WEBSITE = "example-org.github.io"
# GitHub Pages as the pinned provider reads back github_repository_pages for the website repository.
PAGES = {
    "id": "1234", "repository": WEBSITE, "repository_id": 1234, "build_type": "legacy", "cname": None,
    "custom_404": False, "html_url": f"https://{WEBSITE}/", "build_status": "built",
    "api_url": f"https://api.github.com/repos/example-org/{WEBSITE}/pages",
    "public": True, "https_enforced": True, "source": [{"branch": "main", "path": "/"}],
}
ENVIRONMENT = {
    "id": f"{WEBSITE}:github-pages", "repository": WEBSITE, "environment": "github-pages",
    "can_admins_bypass": True, "prevent_self_review": False, "repository_id": 1234, "wait_timer": 0,
    "reviewers": [], "deployment_branch_policy": [{"protected_branches": False, "custom_branch_policies": True}],
}


def pages_delete():
    return {
        "address": "github_repository_pages.website",
        "mode": "managed", "type": "github_repository_pages", "provider_name": "registry.opentofu.org/integrations/github",
        "change": {
            "actions": ["delete"], "before": PAGES, "after": None, "after_unknown": {},
            "before_sensitive": {"source": [{}]}, "after_sensitive": False,
        },
    }


def website_update(**after):
    before = {"name": WEBSITE, "visibility": "public", "description": "Website"}
    return {
        "address": "module.example_org_github_io.github_repository.this",
        "module_address": "module.example_org_github_io",
        "mode": "managed", "type": "github_repository", "provider_name": "registry.opentofu.org/integrations/github",
        "change": {
            "actions": ["update"], "before": before, "after": {**before, **after}, "after_unknown": {},
            "before_sensitive": {}, "after_sensitive": {},
        },
    }


def environment_delete():
    return {
        "address": "github_repository_environment.website_github_pages",
        "mode": "managed", "type": "github_repository_environment",
        "provider_name": "registry.opentofu.org/integrations/github",
        "change": {
            "actions": ["delete"], "before": ENVIRONMENT, "after": None, "after_unknown": {},
            "before_sensitive": {"deployment_branch_policy": [{}], "reviewers": []}, "after_sensitive": False,
        },
    }


# The website's dependency security settings as the pinned provider reads them back.
ALERTS = {"id": "1234", "repository": WEBSITE, "repository_id": 1234, "enabled": True}
SECURITY_UPDATES = {"id": WEBSITE, "repository": WEBSITE, "enabled": True}
SECURITY_SETTINGS = {
    "github_repository_vulnerability_alerts": ("website", ALERTS),
    "github_repository_dependabot_security_updates": ("website", SECURITY_UPDATES),
}


def security_setting(resource_type, actions, before_enabled, after_enabled):
    """A change to one dependency security setting. None stands for the side that doesn't exist."""
    name, values = SECURITY_SETTINGS[resource_type]
    before = None if before_enabled is None else {**values, "enabled": before_enabled}
    after = None if after_enabled is None else {**values, "enabled": after_enabled}
    unknown = {}
    if "create" in actions:
        after = {key: value for key, value in after.items() if key not in {"id", "repository_id"}}
        unknown = {"id": True, **({"repository_id": True} if "repository_id" in values else {})}
    return {
        "address": f"{resource_type}.{name}",
        "mode": "managed", "type": resource_type, "provider_name": "registry.opentofu.org/integrations/github",
        "change": {
            "actions": actions, "before": before, "after": after, "after_unknown": unknown,
            "before_sensitive": {} if before is not None else False,
            "after_sensitive": {} if after is not None else False,
        },
    }


def label_change(actions, before, after, name="dependencies"):
    return {
        "address": f'github_issue_label.website["{name}"]',
        "mode": "managed", "type": "github_issue_label", "provider_name": "registry.opentofu.org/integrations/github",
        "change": {
            "actions": actions, "before": before, "after": after, "after_unknown": {},
            "before_sensitive": {} if before else False, "after_sensitive": {} if after else False,
        },
    }


# The pinned provider's schema for the settings, so their computed identifiers count as provider outputs.
SECURITY_SCHEMAS = {"registry.opentofu.org/integrations/github": {"resource_schemas": {
    "github_repository_vulnerability_alerts": {"block": {"attributes": {
        "enabled": {"type": "bool", "optional": True},
        "id": {"type": "string", "optional": True, "computed": True},
        "repository": {"type": "string", "required": True},
        "repository_id": {"type": "number", "computed": True},
    }}},
    "github_repository_dependabot_security_updates": {"block": {"attributes": {
        "enabled": {"type": "bool", "required": True},
        "id": {"type": "string", "optional": True, "computed": True},
        "repository": {"type": "string", "required": True},
    }}},
}}}


DEPENDENCIES_LABEL = {"repository": WEBSITE, "name": "dependencies", "color": "0366d6",
                      "description": "Pull requests that update a dependency file"}


def website_plan(*resources):
    return {"format_version": "1.2", "terraform_version": "1.13.11", "errored": False, "complete": True,
            "resource_changes": list(resources)}


def security_plan(*resources):
    """A plan with the provider schema and the stack configuration, which sets only repository and enabled."""
    configured = [
        {"address": resource["address"], "expressions": {"repository": {}, "enabled": {"constant_value": True}}}
        for resource in resources if resource["type"] in SECURITY_SETTINGS
    ]
    return {**website_plan(*resources), "_provider_schemas": SECURITY_SCHEMAS,
            "configuration": {"root_module": {"resources": configured}}}


class GithubReviewedApplyTest(unittest.TestCase):
    def setUp(self):
        registered_stacks(self)

    def test_candidate_policy_identifies_visibility_in_both_directions_and_deletes(self):
        public = {"name": "infrastructure", "visibility": "public"}
        private = {"name": "infrastructure", "visibility": "private"}
        for actions, before, after, expected in (
            (["update"], public, {**public, "description": "Updated description"}, "routine"),
            (["update"], public, {**public, "description": "Updated description",
                                  "ignore_vulnerability_alerts_during_read": False}, "routine"),
            (["update"], public, {**public, "description": "Updated description",
                                  "ignore_vulnerability_alerts_during_read": True}, "blocked"),
            (["update"], public, {**public, "has_wiki": True, "topics": ["infra"]}, "routine"),
            (["update"], public, private, "repository-risk"),
            (["update"], private, public, "repository-risk"),
            (["delete"], public, None, "repository-risk"),
            (["delete"], {**public, "archive_on_destroy": True}, None, "blocked"),
            (["update"], public, {**public, "allow_squash_merge": True}, "routine"),
            (["delete", "create"], public, private, "repository-risk"),
            (["create", "delete"], public, private, "repository-risk"),
            (["create"], None, public, "repository-risk"),
        ):
            with self.subTest(actions=actions, before=before, after=after):
                self.assertEqual(rollout_policy(plan(actions, before, after), PROFILE), expected)

    def test_creation_requires_known_settings_and_explicit_visibility(self):
        for visibility, expected in (("private", "routine"), ("public", "repository-risk")):
            with self.subTest(visibility=visibility), tempfile.TemporaryDirectory() as directory:
                data = plan(["create"], None, {"name": "new-repo", "visibility": visibility})
                resource = data["resource_changes"][0]
                expressions = {"name": {}, "visibility": {}}
                data["configuration"] = {"root_module": {"resources": [
                    {"address": resource["address"], "expressions": expressions},
                ]}}
                resource["change"]["after_unknown"] = {"id": True, "topics": True}
                data["_provider_schemas"] = {resource["provider_name"]: {"resource_schemas": {
                    "github_repository": {"block": {"attributes": {
                        "id": {"computed": True}, "topics": {"computed": True, "optional": True},
                    }}},
                }}}
                filename = Path(directory, "plan.json")
                filename.write_text(json.dumps(data))
                self.assertEqual(rollout_policy(data, PROFILE), expected)
                self.assertEqual(len(fingerprint(filename, PROFILE, "fixture-key")), 64)

                expressions["topics"] = {"references": ["other.value"]}
                filename.write_text(json.dumps(data))
                self.assertEqual(rollout_policy(data, PROFILE), "blocked")
                with self.assertRaisesRegex(PreviewError, "unknown material values"):
                    fingerprint(filename, PROFILE, "fixture-key")

                del resource["change"]["after"]["visibility"]
                self.assertEqual(rollout_policy(data, PROFILE), "blocked")

    def test_module_repository_creation_requires_known_settings_and_review(self):
        for visibility, expected in (("private", "routine"), ("public", "repository-risk")):
            with self.subTest(visibility=visibility), tempfile.TemporaryDirectory() as directory:
                data = plan(["create"], None, {"name": "new-repo", "visibility": visibility})
                resource = data["resource_changes"][0]
                resource["address"] = "module.new_repo.github_repository.this"
                resource["module_address"] = "module.new_repo"
                resource["change"]["after_unknown"] = {"id": True}
                expressions = {
                    "name": {"references": ["var.repository.name", "var.repository"]},
                    "visibility": {"references": ["var.repository.visibility", "var.repository"]},
                    "topics": {"references": ["var.repository.topics", "var.repository"]},
                }
                call = {
                    "source": "../../../modules/github-repository",
                    "expressions": {"repository": {"constant_value": {
                        "name": "new-repo", "visibility": visibility, "topics": ["infra"],
                    }}},
                    "module": {"resources": [{
                        "address": "github_repository.this", "expressions": expressions,
                    }]},
                }
                data["configuration"] = {"root_module": {"module_calls": {"new_repo": call}}}
                filename = Path(directory, "plan.json")
                filename.write_text(json.dumps(data))
                self.assertEqual(rollout_policy(data, PROFILE), expected)
                self.assertEqual(len(fingerprint(filename, PROFILE, "fixture-key")), 64)

                resource["change"]["after_unknown"]["topics"] = True
                filename.write_text(json.dumps(data))
                self.assertEqual(rollout_policy(data, PROFILE), "blocked")
                with self.assertRaisesRegex(PreviewError, "unknown material values"):
                    fingerprint(filename, PROFILE, "fixture-key")
                del resource["change"]["after_unknown"]["topics"]
                call["source"] = "../unrelated-module"
                filename.write_text(json.dumps(data))
                self.assertEqual(rollout_policy(data, PROFILE), expected)
                self.assertEqual(len(fingerprint(filename, PROFILE, "fixture-key")), 64)

    def test_a_real_public_repository_create_needs_only_the_repository_risk_opt_in(self):
        # A plan the pinned provider produced for a new public repository through the module, with
        # its provider schema. The provider leaves the unconfigured nested blocks (pages,
        # security_and_analysis and template) unknown until apply.
        fixture = Path(__file__).resolve().parent / "fixtures" / "repository-create" / "plan.json"
        data = json.loads(fixture.read_text())
        data["_provider_schemas"] = json.loads(fixture.with_name("provider-schema.json").read_text())["provider_schemas"]
        self.assertEqual(rollout_policy(data, PROFILE), "repository-risk")
        self.assertEqual(len(fingerprint(fixture, PROFILE, "fixture-key")), 64)

    def test_an_unknown_nested_block_the_configuration_sets_stays_material(self):
        fixture = Path(__file__).resolve().parent / "fixtures" / "repository-create" / "plan.json"
        data = json.loads(fixture.read_text())
        data["_provider_schemas"] = json.loads(fixture.with_name("provider-schema.json").read_text())["provider_schemas"]
        call = data["configuration"]["root_module"]["module_calls"]["example_repository"]
        resource = next(item for item in call["module"]["resources"] if item["address"] == "github_repository.this")
        resource["expressions"]["security_and_analysis"] = [{"references": ["var.security", "var"]}]
        self.assertEqual(rollout_policy(data, PROFILE), "blocked")

    def test_module_repository_changes_preserve_existing_guardrails(self):
        private = {"name": "infrastructure", "visibility": "private"}
        public = {**private, "visibility": "public"}
        for actions, after, expected in (
            (["update"], {**private, "description": "Updated description"}, "routine"),
            (["update"], public, "repository-risk"),
            (["delete"], None, "repository-risk"),
            (["delete", "create"], public, "repository-risk"),
            (["no-op"], private, "blocked"),
        ):
            with self.subTest(actions=actions):
                data = plan(actions, private, after)
                resource = data["resource_changes"][0]
                resource["address"] = "module.infrastructure.github_repository.this"
                resource["module_address"] = "module.infrastructure"
                if actions == ["no-op"]:
                    resource["previous_address"] = "github_repository.infrastructure"
                self.assertEqual(rollout_policy(data, PROFILE), expected)

    def test_turning_off_pages_and_deleting_its_environment_need_the_delete_opt_in(self):
        for name, data, expected in (
            ("pages off", website_plan(pages_delete()), "delete"),
            ("environment delete", website_plan(environment_delete()), "delete"),
            ("both", website_plan(pages_delete(), environment_delete()), "delete"),
            ("pages off with description change", website_plan(pages_delete(), website_update(description="New")), "delete"),
            ("pages off with visibility change", website_plan(pages_delete(), website_update(visibility="private")),
             "repository-risk"),
            ("pages off with rename", website_plan(pages_delete(), website_update(name="renamed")), "repository-risk"),
        ):
            with self.subTest(name):
                self.assertEqual(rollout_policy(data, PROFILE), expected)

    def test_turning_dependency_security_settings_on_is_routine_and_off_needs_repository_risk(self):
        for resource_type in SECURITY_SETTINGS:
            for name, actions, before, after, expected in (
                ("turn on", ["update"], False, True, "routine"),
                ("turn off", ["update"], True, False, "repository-risk"),
                ("create on", ["create"], None, True, "routine"),
                ("create off", ["create"], None, False, "repository-risk"),
                ("delete", ["delete"], True, None, "repository-risk"),
                ("delete while off", ["delete"], False, None, "repository-risk"),
                ("replace", ["delete", "create"], True, True, "repository-risk"),
                ("replace create first", ["create", "delete"], True, True, "repository-risk"),
            ):
                with self.subTest(resource_type, change=name):
                    data = security_plan(security_setting(resource_type, actions, before, after))
                    self.assertEqual(rollout_policy(data, PROFILE), expected)

    def test_turning_a_setting_off_alongside_other_changes_still_needs_repository_risk(self):
        updates_on = security_setting("github_repository_dependabot_security_updates", ["create"], None, True)
        alerts_off = security_setting("github_repository_vulnerability_alerts", ["update"], True, False)
        self.assertEqual(rollout_policy(security_plan(updates_on, alerts_off), PROFILE), "repository-risk")
        self.assertEqual(rollout_policy(security_plan(alerts_off, pages_delete()), PROFILE), "repository-risk")
        self.assertEqual(rollout_policy(security_plan(updates_on, pages_delete()), PROFILE), "delete")

    def test_creating_or_recoloring_a_label_is_routine_and_deleting_one_needs_the_delete_opt_in(self):
        created = label_change(["create"], None, DEPENDENCIES_LABEL)
        created["change"]["after_unknown"] = {"id": True, "etag": True, "url": True}
        # The provider computes the label's id, etag and url; the configuration sets only its inputs.
        create_plan = {
            **website_plan(created),
            "_provider_schemas": {"registry.opentofu.org/integrations/github": {"resource_schemas": {
                "github_issue_label": {"block": {"attributes": {
                    "repository": {"required": True}, "name": {"required": True}, "color": {"required": True},
                    "description": {"optional": True}, "id": {"optional": True, "computed": True},
                    "etag": {"optional": True, "computed": True}, "url": {"computed": True},
                }}},
            }}},
            "configuration": {"root_module": {"resources": [{
                "address": "github_issue_label.website",
                "expressions": {field: {"constant_value": value} for field, value in DEPENDENCIES_LABEL.items()},
            }]}},
        }
        recolored = label_change(["update"], DEPENDENCIES_LABEL, {**DEPENDENCIES_LABEL, "color": "ededed"})
        deleted = label_change(["delete"], DEPENDENCIES_LABEL, None)
        replaced = label_change(["delete", "create"], DEPENDENCIES_LABEL, {**DEPENDENCIES_LABEL, "repository": "other"})
        unexpected = {**create_plan, "resource_changes": [label_change(["create"], None, DEPENDENCIES_LABEL)]}
        unexpected["resource_changes"][0]["change"]["after_unknown"] = {"color": True}
        for name, data, expected in (
            ("create", create_plan, "routine"),
            ("create with unknown color", unexpected, "blocked"),
            ("recolor", website_plan(recolored), "routine"),
            ("delete", website_plan(deleted), "delete"),
            ("replace", website_plan(replaced), "delete"),
            ("delete with rename", website_plan(deleted, website_update(name="renamed")), "repository-risk"),
        ):
            with self.subTest(name):
                self.assertEqual(rollout_policy(data, PROFILE), expected)

    def test_actual_artifact_policy_requires_reviewed_push(self):
        with patch.dict("os.environ", {"STACK_ID": STACK, "GITHUB_EVENT_NAME": "push"}):
            for policy in ("routine", "delete", "repository-risk"):
                check_policy(policy)
            for policy in ("blocked", "no-changes"):
                with self.subTest(policy=policy), self.assertRaises(DeploymentError):
                    check_policy(policy)
        with patch.dict("os.environ", {"STACK_ID": STACK, "GITHUB_EVENT_NAME": "workflow_dispatch",
                                       "ALLOW_DELETE": "true", "GITHUB_RUN_ATTEMPT": "1"}):
            for policy in ("routine", "delete", "repository-risk"):
                with self.subTest(policy=policy), self.assertRaises(DeploymentError):
                    check_policy(policy)

    def test_saved_plan_only_packages_eligible_changes(self):
        public = {"name": "infrastructure", "visibility": "public"}
        for data, policy, message in (
            (plan(["update"], public, {**public, "ignore_vulnerability_alerts_during_read": True}),
             "blocked", "requires a supported change"),
            (plan(["update"], public, {**public, "archived": True}),
             "repository-risk", "requires explicit repository-risk opt-in"),
            (plan(["delete"], public, None), "repository-risk", "requires explicit repository-risk opt-in"),
            (website_plan(pages_delete(), environment_delete()), "delete",
             "requires explicit opt-in for the high-impact changes"),
            (security_plan(security_setting("github_repository_dependabot_security_updates", ["create"], None, True)),
             "routine", "<code>&quot;enabled&quot;</code>: <code>null</code> → <code>true</code>"),
            (security_plan(security_setting("github_repository_vulnerability_alerts", ["update"], True, False)),
             "repository-risk", "requires explicit repository-risk opt-in"),
        ):
            with tempfile.TemporaryDirectory() as directory:
                private = Path(directory)
                (private / "plan.json").write_text(json.dumps(data))
                (private / "plan.tfplan").write_text('{"encryption_version":"v0","encrypted_data":"fixture"}')
                artifact = private / "artifact"
                env = {
                    "STACK_ID": STACK, "STATE_IDENTITY": PROFILE, "GITHUB_REPOSITORY": "test/repo",
                    "GITHUB_SHA": "a" * 40, "GITHUB_RUN_ID": "2", "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_OUTPUT": str(private / "output"),
                    "TF_VAR_shared_state_passphrase": "fixture-passphrase",
                }
                with patch.dict("os.environ", env), redirect_stdout(io.StringIO()) as summary:
                    write_artifact(private, artifact, "saved plan")
                self.assertEqual((artifact / "plan.tfplan").exists(), policy != "blocked")
                self.assertEqual(json.loads((artifact / "provenance.json").read_text())["policy"], policy)
                self.assertIn(message, summary.getvalue())
