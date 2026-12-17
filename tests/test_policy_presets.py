import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/ci"))
from plan_policy import rollout_policy
from stacks import RegistrationError, load_profiles


class PolicyPresetTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "opentofu-client.json"
        env = patch.dict(os.environ, OPENTOFU_CLIENT_CONFIG=str(self.path))
        env.start()
        self.addCleanup(env.stop)
        self.rules = {"scope": {"example_token": {"account_id": ["example"]}}}
        self.config = {
            "credential_profiles": {"example": {
                "plan_environment": "example-plan", "apply_environment": "example-apply", "variables": {},
            }},
            "policy_presets": {"restricted": self.rules},
            "profile_policies": {"example": "restricted"},
        }

    def policy(self, before, after, kind="example_token", actions=None, unknown=None):
        self.path.write_text(json.dumps(self.config))
        resource = {"type": kind, "address": kind + ".main", "mode": "managed",
                    "change": {"actions": actions or ["update"], "before": before, "after": after,
                               "after_unknown": unknown or {}}}
        return rollout_policy({"resource_changes": [resource]}, "example")

    def test_scope_checks_both_sides_even_for_destructive_changes(self):
        owned = {"account_id": "example"}
        foreign = {"account_id": "other"}
        self.assertEqual(self.policy(owned, foreign), "blocked")
        self.assertEqual(self.policy(foreign, owned, actions=["delete", "create"]), "blocked")
        self.assertEqual(self.policy(owned, None, actions=["delete"]), "delete")
        self.assertEqual(self.policy(owned, owned, actions=["create", "delete"]), "delete")
        self.assertEqual(self.policy(owned, foreign, "example_widget"), "routine")

    def test_computed_fields_cannot_hide_restricted_values(self):
        self.rules["scope"]["example_token"] = {"id": ["example"]}
        self.assertEqual(self.policy(None, {"id": "example"}, actions=["create"], unknown={"id": True}), "blocked")

    def test_permission_subset_and_visibility(self):
        self.rules["permissions"] = {"example_token": {"permissions": ["read", "list"]}}
        owned = {"account_id": "example", "permissions": ["read"]}
        self.assertEqual(self.policy(owned, dict(owned, permissions=["read", "write"])), "blocked")
        self.assertEqual(self.policy(owned, dict(owned, permissions=["list"])), "routine")
        self.rules["elevated"] = {"example_repository": ["visibility"]}
        self.assertEqual(self.policy({"visibility": "private"}, {"visibility": "public"},
                                     "example_repository"), "repository-risk")

    def test_invalid_presets_fail_registration(self):
        for presets in ({"github-repositories": self.rules}, {"bad": {"delete": "routine"}},
                        {"bad": {"scope": {"example_token": {"account_id": "example"}}}},
                        {"bad": {"permissions": {"example_token": {"permissions": []}}}},
                        {"bad": {"elevated": {"example_repository": "visibility"}}}):
            with self.subTest(presets=presets), self.assertRaises(RegistrationError):
                self.config["policy_presets"] = {"restricted": self.rules, **presets}
                self.path.write_text(json.dumps(self.config))
                load_profiles()

    def test_elevated_requires_reviewed_push_even_with_manual_delete_confirmation(self):
        import deployment

        self.rules["elevated"] = {"example_repository": ["visibility"]}
        self.path.write_text(json.dumps(self.config))
        with patch("stacks.load_stacks", return_value={"sample": {"credential_profile": "example"}}), \
                patch.dict(os.environ, STACK_ID="sample", GITHUB_EVENT_NAME="push",
                           ALLOW_DELETE="true", GITHUB_RUN_ATTEMPT="1"):
            deployment.check_policy("repository-risk")
            os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
            with self.assertRaises(deployment.DeploymentError):
                deployment.check_policy("repository-risk")
