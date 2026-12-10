from copy import deepcopy
import unittest

import registry_fixture  # noqa: F401  Puts the CI modules on the import path.
from plan_policy import rollout_policy


RECORD = {"name": "example.com", "type": "TXT", "content": "v=spf1 -all", "ttl": 1}


def plan(actions, before=RECORD, after=RECORD, resource_type="cloudflare_dns_record", **resource):
    return {
        "format_version": "1.2", "terraform_version": "1.13.11", "errored": False, "complete": True,
        "resource_changes": [{
            "address": f"{resource_type}.spf", "mode": "managed", "type": resource_type,
            "provider_name": "registry.opentofu.org/cloudflare/cloudflare",
            "change": {
                "actions": actions, "before": before, "after": after, "after_unknown": {},
                "before_sensitive": {}, "after_sensitive": {},
            },
            **resource,
        }],
    }


class ZonePlanPolicyTest(unittest.TestCase):
    def test_creates_and_updates_are_routine_and_deletes_are_high_impact(self):
        for actions, before, after, expected in (
            (["no-op"], RECORD, RECORD, "no-changes"),
            (["create"], None, RECORD, "routine"),
            (["update"], RECORD, {**RECORD, "ttl": 300}, "routine"),
            (["delete"], RECORD, None, "delete"),
            (["delete", "create"], RECORD, {**RECORD, "type": "MX"}, "delete"),
            (["create", "delete"], RECORD, {**RECORD, "type": "MX"}, "delete"),
        ):
            with self.subTest(actions=actions):
                self.assertEqual(rollout_policy(plan(actions, before, after), "cloudflare-zone"), expected)

    def test_imports_moves_drift_unknowns_and_incomplete_plans_are_blocked(self):
        update = plan(["update"], RECORD, {**RECORD, "ttl": 300})
        cases = {
            "import": plan(["update"], RECORD, {**RECORD, "ttl": 300}),
            "move": plan(["no-op"], previous_address="cloudflare_dns_record.old"),
            "deposed": plan(["delete"], RECORD, None, deposed="00000001"),
            "unknown": plan(["update"], RECORD, {**RECORD, "content": None}),
            "drift": {**deepcopy(update), "resource_drift": deepcopy(update["resource_changes"])},
            "incomplete": {**deepcopy(update), "complete": False},
            "errored": {**deepcopy(update), "errored": True},
            "not applyable": {**deepcopy(update), "applyable": False},
            "data source": plan(["update"], RECORD, {**RECORD, "ttl": 300}, mode="data"),
        }
        cases["import"]["resource_changes"][0]["change"]["importing"] = {"id": "fixture"}
        cases["unknown"]["resource_changes"][0]["change"]["after_unknown"] = {"content": True}
        for name, data in cases.items():
            with self.subTest(name):
                self.assertEqual(rollout_policy(data, "cloudflare-zone"), "blocked")

    def test_output_changes_follow_the_same_classes(self):
        for actions, expected in ((["create"], "routine"), (["delete"], "delete"), (["delete", "create"], "blocked")):
            with self.subTest(actions=actions):
                data = plan(["no-op"])
                data["output_changes"] = {"zone": {"actions": actions}}
                self.assertEqual(rollout_policy(data, "cloudflare-zone"), expected)


    def test_the_zone_stack_owns_its_settings_dnssec_and_email_records_only(self):
        for name, resource_type, values, expected in (
            ("SPF", "cloudflare_dns_record", RECORD, "routine"),
            ("null MX", "cloudflare_dns_record", {**RECORD, "type": "MX", "content": "."}, "routine"),
            ("DMARC", "cloudflare_dns_record", {**RECORD, "name": "_dmarc.example.com"}, "routine"),
            ("zone setting", "cloudflare_zone_setting", {"setting_id": "ssl", "value": "strict"}, "routine"),
            ("DNSSEC", "cloudflare_zone_dnssec", {"status": "active"}, "routine"),
            ("website apex", "cloudflare_dns_record", {**RECORD, "type": "CNAME", "content": "x.pages.dev"}, "blocked"),
            ("www", "cloudflare_dns_record", {**RECORD, "name": "www.example.com", "type": "A"}, "blocked"),
            ("another host's TXT", "cloudflare_dns_record", {**RECORD, "name": "x.example.com"}, "blocked"),
            ("another zone's TXT", "cloudflare_dns_record", {**RECORD, "name": "example.net"}, "blocked"),
            ("ruleset", "cloudflare_ruleset", {"kind": "zone", "phase": "http_request_dynamic_redirect"}, "blocked"),
            ("Pages project", "cloudflare_pages_project", {"name": "example-site"}, "blocked"),
        ):
            with self.subTest(name):
                self.assertEqual(rollout_policy(plan(["create"], None, values, resource_type), "cloudflare-zone"), expected)
                self.assertEqual(
                    rollout_policy(plan(["delete"], values, None, resource_type), "cloudflare-zone"),
                    "delete" if expected == "routine" else expected,
                )


if __name__ == "__main__":
    unittest.main()
