from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from reviewed_plan import classify_change, has_material_drift, output_policy, render_change


class GenericRepositoryPlanTests(unittest.TestCase):
    def test_nested_diff_distinguishes_json_types_and_masks_both_sides(self):
        summary = render_change({
            "address": "example_widget.main", "type": "example_widget",
            "change": {
                "actions": ["update"],
                "before": {"config": {"flag": 1}, "key": "old-secret"},
                "after": {"config": {"flag": True}, "optional": None, "key": "new-secret"},
                "after_sensitive": {"key": True},
            },
        })
        self.assertIn("config.flag", summary)
        self.assertIn("<code>1</code> → <code>true</code>", summary)
        self.assertIn("_absent_ → <code>null</code>", summary)
        self.assertIn("_sensitive_", summary)
        self.assertNotIn("secret", summary)

    def test_new_resource_needs_no_resource_specific_policy(self):
        resource = {
            "address": "provider_new_resource.example",
            "type": "provider_new_resource",
            "mode": "managed",
            "change": {
                "actions": ["create"],
                "before": None,
                "after": {"enabled": True, "token": "private-fixture"},
                "after_sensitive": {"token": True},
                "after_unknown": {"id": True},
            },
        }
        self.assertEqual(classify_change({}, resource), "routine")
        summary = render_change(resource)
        self.assertIn("enabled", summary)
        self.assertIn("_sensitive_", summary)
        self.assertNotIn("private-fixture", summary)

        unknown = deepcopy(resource)
        unknown["change"]["after_unknown"]["enabled"] = True
        self.assertEqual(classify_change({}, unknown), "blocked")

        replacement = deepcopy(resource)
        replacement["change"]["actions"] = ["delete", "create"]
        replacement["change"]["before"] = {"enabled": False}
        self.assertEqual(classify_change({}, replacement), "risk")

    def test_issue_label_changes_show_name_color_and_description(self):
        label = {"repository": "site", "name": "github-actions", "color": "000000",
                 "description": "Pull requests that update GitHub Actions code"}
        create = {
            "address": 'github_issue_label.website["github-actions"]', "type": "github_issue_label",
            "mode": "managed",
            "change": {"actions": ["create"], "before": None, "after": label,
                       "after_unknown": {"id": True, "etag": True, "url": True}},
        }
        summary = render_change(create)
        self.assertIn("**Create**", summary)
        self.assertIn("- <code>&quot;name&quot;</code>: <code>null</code> → <code>&quot;github-actions&quot;</code>",
                      summary)
        self.assertIn("- <code>&quot;color&quot;</code>: <code>null</code> → <code>&quot;000000&quot;</code>", summary)
        self.assertIn("- <code>&quot;description&quot;</code>: <code>null</code> → "
                      "<code>&quot;Pull requests that update GitHub Actions code&quot;</code>", summary)

        update = {**create, "change": {"actions": ["update"], "before": label,
                                       "after": {**label, "color": "ededed", "description": "CI"},
                                       "after_unknown": {}}}
        summary = render_change(update)
        self.assertIn("- <code>&quot;color&quot;</code>: <code>&quot;000000&quot;</code> → "
                      "<code>&quot;ededed&quot;</code>", summary)
        self.assertIn("- <code>&quot;description&quot;</code>: "
                      "<code>&quot;Pull requests that update GitHub Actions code&quot;</code> → "
                      "<code>&quot;CI&quot;</code>", summary)
        self.assertNotIn("&quot;name&quot;", summary)

        delete = {**create, "change": {"actions": ["delete"], "before": label, "after": None}}
        summary = render_change(delete)
        self.assertIn("**Delete**", summary)
        self.assertIn("- <code>&quot;color&quot;</code>: <code>&quot;000000&quot;</code> → <code>null</code>", summary)

    def test_issue_label_description_markup_is_escaped(self):
        label = {"name": "npm", "color": "cb3837", "description": "@team [x](y) `z` | *w*"}
        resource = {"address": "github_issue_label.npm", "type": "github_issue_label", "mode": "managed",
                    "change": {"actions": ["create"], "before": None, "after": label, "after_unknown": {}}}
        summary = render_change(resource)
        self.assertIn("&#64;team", summary)
        for raw in ("@team", "[x]", "`z`", " | ", "*w*"):
            self.assertNotIn(raw, summary)

    def test_provider_schema_distinguishes_outputs_from_explicit_inputs(self):
        provider = "registry.opentofu.org/example/example"
        resource = {
            "type": "example_resource", "provider_name": provider,
            "address": 'module.project["a.b"].example_resource.this[0]', "mode": "managed",
            "change": {"actions": ["create"], "before": None, "after": {"enabled": True},
                       "after_unknown": {"endpoint": True}},
        }
        expressions = {"enabled": {}}
        plan = {
            "_provider_schemas": {provider: {"resource_schemas": {"example_resource": {
                "block": {"attributes": {"endpoint": {"computed": True, "optional": True}}},
            }}}},
            "configuration": {"root_module": {"module_calls": {"project": {
                "module": {"resources": [{"address": "example_resource.this", "expressions": expressions}]},
            }}}},
        }
        self.assertEqual(classify_change(plan, resource), "routine")
        expressions["endpoint"] = {"references": ["other.endpoint"]}
        self.assertEqual(classify_change(plan, resource), "blocked")

    def test_output_changes_follow_routine_and_high_impact_policy(self):
        for action, expected in (("create", "routine"), ("update", "routine"), ("delete", "delete")):
            with self.subTest(action=action):
                plan = {"output_changes": {"endpoint": {"actions": [action]}}}
                self.assertEqual(output_policy(plan, "delete"), expected)

    def test_only_ruleset_etag_refresh_is_ignored(self):
        resource = {
            "mode": "managed", "type": "github_repository_ruleset",
            "provider_name": "registry.opentofu.org/integrations/github",
            "change": {"actions": ["update"], "before": {"etag": "create", "enforcement": "active"},
                       "after": {"etag": "read", "enforcement": "active"}},
        }
        plan = {"resource_drift": [resource]}
        self.assertFalse(has_material_drift(plan))
        resource["change"]["after"]["enforcement"] = "disabled"
        self.assertTrue(has_material_drift(plan))
        resource["change"]["after"]["enforcement"] = "active"
        resource["type"] = "github_repository"
        self.assertTrue(has_material_drift(plan))

    def test_refresh_of_computed_fields_and_defaults_filled_in_is_not_material_drift(self):
        provider = "registry.opentofu.org/example/example"
        attributes = {
            "status": {"computed": True},
            "validation_data": {"computed": True},
            "wait_timer": {"optional": True},
            "name": {"required": True},
        }
        before = {"name": "site", "status": "initializing", "validation_data": {"status": "initializing"},
                  "wait_timer": None}
        resource = {
            "mode": "managed", "type": "example_resource", "provider_name": provider,
            "change": {"actions": ["update"], "before": before,
                       "after": {**before, "status": "pending", "validation_data": {"status": "pending"},
                                 "wait_timer": 0}},
        }
        schemas = {provider: {"resource_schemas": {"example_resource": {"block": {"attributes": attributes}}}}}
        plan = {"resource_drift": [resource], "_provider_schemas": schemas}
        self.assertFalse(has_material_drift(plan))
        for field, value in (("wait_timer", 30), ("name", "renamed")):
            with self.subTest(field=field):
                drifted = {**resource["change"]["after"], field: value}
                changed = {**resource, "change": {**resource["change"], "after": drifted}}
                self.assertTrue(has_material_drift({**plan, "resource_drift": [changed]}))
        # Without the provider schema, no field can be shown to be computed.
        self.assertTrue(has_material_drift({"resource_drift": [resource]}))


    def test_unfamiliar_resource_uses_schema_and_destructive_opt_in(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/ci"))
        from plan_policy import rollout_policy

        resource = {
            "address": "example_widget.main", "type": "example_widget", "mode": "managed",
            "provider_name": "registry.opentofu.org/example/example",
        }
        nodes = {"nested_type": {"attributes": {"endpoint": {"computed": True}, "size": {"required": True}}}}
        schema = {"block": {"attributes": {"nodes": nodes}}}
        plan = {"resource_changes": [resource], "_provider_schemas": {
            resource["provider_name"]: {"resource_schemas": {"example_widget": schema}},
        }}
        old = {"nodes": [{"size": "small"}]}
        new = {"nodes": [{"size": "large"}]}
        for actions, expected in (
            (["create"], "routine"), (["update"], "routine"), (["delete"], "delete"),
            (["delete", "create"], "delete"), (["create", "delete"], "delete"), (["forget"], "blocked"),
        ):
            with self.subTest(actions=actions):
                resource["change"] = {
                    "actions": actions, "before": None if actions == ["create"] else old,
                    "after": None if actions == ["delete"] else new,
                    "after_unknown": {} if actions == ["delete"] else {"nodes": [{"endpoint": True}]},
                }
                self.assertEqual(rollout_policy(plan, "github-repositories"), expected)
                with patch("stacks.load_profiles", return_value={"example": {}}):
                    self.assertEqual(rollout_policy(plan, "example"), expected)
                    self.assertEqual(rollout_policy(plan, "unregistered"), "blocked")
        resource["change"].update(actions=["update"], after_unknown={"nodes": [{"size": True}]})
        self.assertEqual(rollout_policy(plan, "github-repositories"), "blocked")

    def test_configured_identifier_is_material_without_a_schema(self):
        resource = {
            "address": "example_widget.main", "type": "example_widget", "mode": "managed",
            "change": {"actions": ["create"], "after": {"size": "large"}, "after_unknown": {"id": True}},
        }
        config = {"address": resource["address"], "expressions": {"id": {"references": ["var.id"]}}}
        plan = {"configuration": {"root_module": {"resources": [config]}}}
        self.assertEqual(classify_change(plan, resource), "blocked")
