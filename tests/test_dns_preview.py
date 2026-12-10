"""Sanitized rendering of Cloudflare DNS plans, as the PR preview and saved plan summaries show them."""

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


RENDERER = Path(__file__).resolve().parents[1] / "scripts/plan_rendering.py"


class DnsPreviewTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)

    def run_script(self, *args):
        return subprocess.run([sys.executable, RENDERER, *args], cwd=self.folder, capture_output=True, text=True)

    def render(self, changes):
        plan = self.folder / "plan.json"
        plan.write_text(json.dumps({"format_version": "1.2", "resource_changes": changes}))
        return self.run_script(str(plan))

    def test_render_shows_ordinary_changes_and_redacts_both_sensitive_sides(self):
        def change(address, record_type, before, after, before_mask, after_mask):
            return {
                "address": "cloudflare_dns_record." + address,
                "mode": "managed",
                "type": "cloudflare_dns_record",
                "change": {
                    "actions": ["update"],
                    "before": {"name": address + ".example.com", "type": record_type, "content": before},
                    "after": {"name": address + ".example.com", "type": record_type, "content": after},
                    "before_sensitive": before_mask,
                    "after_sensitive": after_mask,
                    "after_unknown": {},
                },
            }

        public = change("ordinary", "TXT", "ordinary-old", "ordinary-new", {}, {})
        sensitive = change("verification", "TXT", "sensitive-old", "sensitive-new", {}, {"content": True})
        prior = change("formerly_sensitive", "TXT", "private-old", "private-new", {"content": True}, {})
        unchanged = copy.deepcopy(public)
        unchanged["address"] = "cloudflare_dns_record.unchanged"
        unchanged["change"]["actions"] = ["no-op"]
        imported = change(
            "imported", "TXT", '"google-site-verification=visible-in-old-state"', "new-private-value", {}, {},
        )
        removed = change(
            "removed", "TXT", '"atlassian-domain-verification=visible-in-removed-state"', None, {}, False,
        )
        removed["change"].update(actions=["delete"], after=None)
        result = self.render([public, sensitive, prior, unchanged, imported, removed])
        self.assertEqual(result.returncode, 0, result.stderr)
        for visible in ("ordinary-old", "ordinary-new", "verification.example.com", "Update"):
            self.assertIn(visible, result.stdout)
        for hidden in ("sensitive-old", "sensitive-new", "private-old", "private-new", "unchanged",
                       "visible-in-old-state", "new-private-value", "visible-in-removed-state"):
            self.assertNotIn(hidden, result.stdout + result.stderr)

    def test_render_distinguishes_state_only_and_changed_sensitive_value(self):
        def sensitive_update(name, before, after, unknown=None):
            return {
                "address": "cloudflare_dns_record." + name,
                "mode": "managed",
                "type": "cloudflare_dns_record",
                "change": {
                    "actions": ["update"],
                    "before": {"type": "TXT", "content": before},
                    "after": {"type": "TXT", "content": after},
                    "before_sensitive": {},
                    "after_sensitive": {"content": True},
                    "after_unknown": unknown or {},
                },
            }

        result = self.render([
            sensitive_update("metadata_only", "same-private-value", "same-private-value"),
            sensitive_update("value_change", "private-old-value", "private-new-value"),
            sensitive_update("value_unknown", "unknown-private-value", "unknown-private-value", {"content": True}),
        ])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("State-only sensitivity update"), 1)
        self.assertIn("_sensitive (unchanged)_", result.stdout)
        self.assertIn("_sensitive (changed)_", result.stdout)
        self.assertIn("_sensitive (known after apply)_", result.stdout)
        self.assertNotIn("private-value", result.stdout)
        self.assertNotIn("private-old-value", result.stdout)
        self.assertNotIn("private-new-value", result.stdout)

    def test_deployment_allows_creates_and_updates_and_verifies_only_zero_changes(self):
        plan = self.folder / "plan.json"
        resource = {
            "address": "cloudflare_dns_record.fixture",
            "mode": "managed",
            "type": "cloudflare_dns_record",
            "change": {
                "before": None,
                "after": {"type": "TXT", "content": "disposable-value"},
                "before_sensitive": False,
                "after_sensitive": {},
                "after_unknown": {},
            },
        }
        for actions, allowed in (
            (["create"], True), (["update"], True), (["no-op"], True),
            (["delete"], False), (["delete", "create"], False), (["create", "delete"], False),
        ):
            with self.subTest(actions=actions):
                resource["change"]["actions"] = actions
                plan.write_text(json.dumps({"format_version": "1.2", "errored": False, "resource_changes": [resource]}))
                saved = self.run_script(str(plan), "plan")
                verified = self.run_script(str(plan), "verify")
                self.assertEqual(saved.returncode == 0, allowed, saved.stderr)
                self.assertEqual(verified.returncode == 0, actions == ["no-op"], verified.stderr)
                self.assertNotIn("disposable-value", verified.stdout + verified.stderr)

    def test_render_shows_zone_setting_values_readably(self):
        def setting(address, actions, before, after):
            return {
                "address": "cloudflare_zone_setting." + address,
                "mode": "managed",
                "type": "cloudflare_zone_setting",
                "change": {
                    "actions": actions,
                    "before": before,
                    "after": after,
                    "before_sensitive": False if before is None else {},
                    "after_sensitive": {},
                    "after_unknown": {"id": True, "editable": True, "modified_on": True} if before is None else {},
                },
            }

        result = self.render([
            setting("ssl", ["create"], None, {"zone_id": "zone", "setting_id": "ssl", "value": "strict"}),
            setting(
                "min_tls_version", ["update"],
                {"zone_id": "zone", "setting_id": "min_tls_version", "value": "1.0", "editable": True},
                {"zone_id": "zone", "setting_id": "min_tls_version", "value": "1.2", "editable": True},
            ),
        ])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "**Create** <code>&quot;cloudflare&#95;zone&#95;setting.ssl&quot;</code>\n\n"
            "| Zone setting | Before | After |\n| --- | --- | --- |\n"
            "| <code>&quot;ssl&quot;</code> | — | <code>&quot;strict&quot;</code> |\n",
            result.stdout,
        )
        self.assertIn(
            "**Update** <code>&quot;cloudflare&#95;zone&#95;setting.min&#95;tls&#95;version&quot;</code>\n\n"
            "| Zone setting | Before | After |\n| --- | --- | --- |\n"
            "| <code>&quot;min&#95;tls&#95;version&quot;</code> | <code>&quot;1.0&quot;</code> | <code>&quot;1.2&quot;</code> |\n",
            result.stdout,
        )

    def test_render_shows_dnssec_status_readably_without_computed_key_material(self):
        result = self.render([{
            "address": "cloudflare_zone_dnssec.zone",
            "mode": "managed",
            "type": "cloudflare_zone_dnssec",
            "change": {
                "actions": ["update"],
                "before": {"zone_id": "zone", "status": "disabled", "public_key": "OLD-KEY", "ds": None},
                "after": {"zone_id": "zone", "status": "active", "public_key": "OLD-KEY", "ds": None},
                "before_sensitive": {},
                "after_sensitive": {},
                "after_unknown": {"ds": True, "digest": True, "modified_on": True},
            },
        }])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "**Update** <code>&quot;cloudflare&#95;zone&#95;dnssec.zone&quot;</code>\n\n"
            "| Field | Before | After |\n| --- | --- | --- |\n"
            "| status | <code>&quot;disabled&quot;</code> | <code>&quot;active&quot;</code> |\n",
            result.stdout,
        )
        self.assertNotIn("OLD-KEY", result.stdout)
        self.assertNotIn("ds", result.stdout.replace("dnssec", ""))

    def test_render_redacts_sensitive_zone_setting_values(self):
        result = self.render([{
            "address": "cloudflare_zone_setting.secret",
            "mode": "managed",
            "type": "cloudflare_zone_setting",
            "change": {
                "actions": ["update"],
                "before": {"zone_id": "zone", "setting_id": "secret", "value": "PRIVATE-OLD"},
                "after": {"zone_id": "zone", "setting_id": "secret", "value": "PRIVATE-NEW"},
                "before_sensitive": {},
                "after_sensitive": {"value": True},
                "after_unknown": {},
            },
        }])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| _sensitive_ | _sensitive_ |", result.stdout)
        self.assertNotIn("PRIVATE", result.stdout + result.stderr)

    def test_render_shows_txt_and_mx_records_readably(self):
        def record(address, after):
            return {
                "address": "cloudflare_dns_record." + address,
                "mode": "managed",
                "type": "cloudflare_dns_record",
                "change": {
                    "actions": ["create"],
                    "before": None,
                    "after": {"zone_id": "zone", "proxied": False, "ttl": 1, **after},
                    "before_sensitive": False,
                    "after_sensitive": {},
                    "after_unknown": {"id": True, "created_on": True},
                },
            }

        result = self.render([
            record("spf", {"name": "example.com", "type": "TXT", "content": '"v=spf1 -all"'}),
            record("dmarc", {"name": "_dmarc.example.com", "type": "TXT", "content": '"v=DMARC1; p=reject;"'}),
            record("null_mx", {"name": "example.com", "type": "MX", "content": ".", "priority": 0}),
        ])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| content | — | <code>&quot;v=spf1 -all&quot;</code> |\n", result.stdout)
        self.assertIn("| content | — | <code>&quot;v=DMARC1; p=reject;&quot;</code> |\n", result.stdout)
        self.assertIn(
            "**Create** <code>&quot;cloudflare&#95;dns&#95;record.null&#95;mx&quot;</code>\n\n"
            "| Field | Before | After |\n| --- | --- | --- |\n"
            "| name | — | <code>&quot;example.com&quot;</code> |\n"
            "| type | — | <code>&quot;MX&quot;</code> |\n"
            "| content | — | <code>&quot;.&quot;</code> |\n"
            "| ttl | — | <code>1</code> |\n"
            "| proxied | — | <code>false</code> |\n"
            "| priority | — | <code>0</code> |\n",
            result.stdout,
        )

    def test_render_fails_closed_when_sensitivity_metadata_is_missing(self):
        result = self.render([{
            "address": "cloudflare_dns_record.invalid",
            "mode": "managed",
            "type": "cloudflare_dns_record",
            "change": {
                "actions": ["create"],
                "before": None,
                "after": {"name": "record.example.com", "type": "TXT", "content": "PRIVATE"},
                "after_unknown": {},
            },
        }])
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("PRIVATE", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
