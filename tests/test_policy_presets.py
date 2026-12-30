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

    def policy(self, before, after, kind="example_token", actions=None, unknown=None, address=None):
        self.path.write_text(json.dumps(self.config))
        resource = {"type": kind, "address": address or kind + ".main", "mode": "managed",
                    "change": {"actions": actions or ["update"], "before": before, "after": after,
                               "after_unknown": unknown or {}}}
        return rollout_policy({"resource_changes": [resource]}, "example")

    def test_identity_provider_boundary_checks_new_and_existing_resources(self):
        kind = "example_identity_provider"
        self.rules["allowed_types"] = [kind]
        token = {"account_id": "example"}
        self.assertEqual(self.policy(None, {"name": "example"}, kind, ["create"]), "routine")
        self.assertEqual(self.policy(None, token, actions=["create"]), "blocked")
        self.assertEqual(self.policy(token, None, actions=["delete"]), "blocked")
        self.assertEqual(self.policy(token, token, actions=["no-op"]), "blocked")
        self.rules["allowed_addresses"] = [kind + ".other"]
        self.assertEqual(self.policy(None, {"name": "example"}, kind, ["create"]), "blocked")
        self.assertEqual(self.policy({"name": "example"}, None, kind, ["delete"]), "blocked")
        self.rules["allowed_addresses"] = [kind + ".main"]
        self.assertEqual(self.policy(None, {"name": "example"}, kind, ["create"]), "routine")

    def test_protected_bucket_cannot_be_destroyed_even_with_confirmation(self):
        import deployment

        bucket = {"name": "example"}
        self.rules["prevent_destroy"] = ["example_bucket.main"]
        self.assertEqual(self.policy(bucket, bucket, "example_bucket"), "routine")
        self.assertEqual(self.policy({"name": "example"}, None, "example_other", ["delete"]), "delete")
        with patch("stacks.load_stacks", return_value={"sample": {"credential_profile": "example"}}), \
                patch.dict(os.environ, STACK_ID="sample", GITHUB_EVENT_NAME="workflow_dispatch",
                           ALLOW_DELETE="true", GITHUB_RUN_ATTEMPT="1"):
            for actions in (["delete"], ["delete", "create"], ["create", "delete"]):
                with self.subTest(actions=actions):
                    result = self.policy(bucket, None if actions == ["delete"] else bucket, "example_bucket", actions)
                    self.assertEqual(result, "blocked")
                    with self.assertRaises(deployment.DeploymentError):
                        deployment.check_policy(result)

    def test_adopted_address_cannot_be_created_or_replaced(self):
        self.rules["prevent_create"] = ["example_bucket.state"]
        bucket = {"name": "example"}
        self.assertEqual(self.policy(None, bucket, "example_bucket", ["create"], address="example_bucket.state"), "blocked")
        self.assertEqual(self.policy(None, bucket, "example_bucket", ["create"]), "routine")
        self.assertEqual(self.policy(bucket, {"name": "new"}, "example_bucket", ["update"],
                                     address="example_bucket.state"), "routine")
        for actions in (["delete", "create"], ["create", "delete"]):
            with self.subTest(actions=actions):
                self.assertEqual(self.policy(
                    bucket, bucket, "example_bucket", actions, address="example_bucket.state"), "blocked")

    def test_scope_can_require_an_absent_or_null_attribute(self):
        self.rules["scope"]["example_token"] = {"zone_id": [None]}
        self.assertEqual(self.policy(None, {"name": "example"}, actions=["create"]), "routine")
        self.assertEqual(self.policy(None, {"name": "example", "zone_id": None}, actions=["create"]), "routine")
        self.assertEqual(self.policy(None, {"name": "example", "zone_id": "zone"}, actions=["create"]), "blocked")
        self.assertEqual(self.policy({"name": "example"}, {"name": "example", "zone_id": "zone"}), "blocked")
        self.assertEqual(self.policy(
            None, {"name": "example", "zone_id": "zone"}, actions=["create"], unknown={"zone_id": True}), "blocked")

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
                        {"bad": {"allowed_types": ["*"]}},
                        {"bad": {"allowed_addresses": []}},
                        {"bad": {"prevent_destroy": [" example_bucket.main"]}},
                        {"bad": {"prevent_create": []}},
                        {"bad": {"prevent_create": [" example_bucket.main"]}},
                        {"bad": {"permissions": {"example_token": {"permissions": [None]}}}},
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

    def token(self):
        grant = {"resources": {"zone.example": "*"}, "permission_groups": [{"id": "read"}]}
        self.rules["token_roles"] = {"example_token": {"example-reader": [grant]}}
        return {"account_id": "example", "name": "example-reader", "policies": [
            {"effect": "allow", "resources": json.dumps(grant["resources"]), "permission_groups": [{"id": "read"}]}
        ]}

    def test_unchanged_token_must_match_role_on_both_sides_of_mixed_plan(self):
        token = self.token()
        self.path.write_text(json.dumps(self.config))
        unchanged = {"actions": ["no-op"], "before": token, "after": token}
        plan = {"resource_changes": [
            {"type": "example_other", "address": "example_other.main", "mode": "managed",
             "change": {"actions": ["create"], "before": None, "after": {"name": "example"}}},
            {"type": "example_token", "address": "example_token.main", "mode": "managed",
             "change": unchanged},
        ]}
        self.assertEqual(rollout_policy(plan, "example"), "routine")
        for side in ("before", "after"):
            with self.subTest(side=side), patch.dict(unchanged, {side: dict(token, name="other")}):
                self.assertEqual(rollout_policy(plan, "example"), "blocked")

    def test_role_accepts_encoded_scoped_grant(self):
        self.assertEqual(self.policy(None, self.token(), actions=["create"]), "routine")

    def test_every_statement_must_match_one_role_grant_on_each_side(self):
        token = self.token()
        for override in ({"resources": '{"zone.other":"*"}'}, {"resources": {"bucket.other": "*"}},
                         {"resources": {"*": "*"}}, {"resources": "{"}, {"effect": "deny"},
                         {"permission_groups": [{"id": "read"}, {"id": "write"}]},
                         {"permission_groups": [{"id": "read", "meta": {"scope": "other"}}]},
                         {"permission_groups": []}):
            with self.subTest(override=override):
                statements = token["policies"]
                bad = dict(token, policies=statements + [dict(statements[0], **override)])
                self.assertEqual(self.policy(None, bad, actions=["create"]), "blocked")
                self.assertEqual(self.policy(bad, token, actions=["delete", "create"]), "blocked")
                self.assertEqual(self.policy(bad, None, actions=["delete"]), "blocked")
        self.assertEqual(self.policy(token, dict(token, name="other")), "blocked")
        self.assertEqual(self.policy(token, token, unknown={"policies": [{"resources": True}]}), "blocked")

    def test_invalid_role_grants_fail_registration(self):
        for grant in ({}, {"resources": {}, "permission_groups": [{"id": "read"}]},
                      {"resources": {"zone.example": "*"}, "permission_groups": [{"id": None}]}):
            self.rules["token_roles"] = {"example_token": {"reader": [grant]}}
            self.path.write_text(json.dumps(self.config))
            with self.subTest(grant=grant), self.assertRaises(RegistrationError):
                load_profiles()

    def test_confirmations_cannot_authorize_a_foreign_token(self):
        import deployment

        token = self.token()
        token["policies"][0]["resources"] = {"zone.other": "*"}
        policy = self.policy(token, None, actions=["delete"])
        for event in ("push", "workflow_dispatch"):
            with patch("stacks.load_stacks", return_value={"sample": {"credential_profile": "example"}}), \
                    patch.dict(os.environ, STACK_ID="sample", GITHUB_EVENT_NAME=event,
                               ALLOW_DELETE="true", GITHUB_RUN_ATTEMPT="1"), \
                    self.assertRaises(deployment.DeploymentError):
                deployment.check_policy(policy)

    def test_bucket_and_group_scope_must_match_together(self):
        token = self.token()
        grant = self.rules["token_roles"]["example_token"]["example-reader"][0]
        grant["resources"] = {"account.example": {"bucket.example": "*"}}
        grant["permission_groups"] = [{"id": "read", "meta": {"scope": "bucket"}}]
        statement = token["policies"][0]
        statement.update(grant)
        self.assertEqual(self.policy(None, token, actions=["create"]), "routine")
        statement["resources"] = '{"account.example":{"bucket.other":"*","bucket.example":"*"}}'
        self.assertEqual(self.policy(None, token, actions=["create"]), "blocked")
        statement["resources"] = '{"account.example":{"bucket.example":"other","bucket.example":"*"}}'
        self.assertEqual(self.policy(None, token, actions=["create"]), "blocked")
        del self.rules["token_roles"]
        self.assertEqual(self.policy(None, token, actions=["create"]), "routine")
