import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from plan_fingerprint import fingerprint, PreviewError


class FingerprintTests(unittest.TestCase):
    def test_sensitive_material_values_change_the_fingerprint(self):
        plan = {
            "format_version": "1.2",
            "terraform_version": "1.13.11",
            "errored": False,
            "complete": True,
            "resource_changes": [{
                "address": "cloudflare_dns_record.example",
                "mode": "managed",
                "type": "cloudflare_dns_record",
                "provider_name": "registry.opentofu.org/cloudflare/cloudflare",
                "change": {
                    "actions": ["update"], "before": {"content": "old-private"},
                    "after": {"content": "new-private"}, "after_unknown": {},
                    "before_sensitive": {"content": True}, "after_sensitive": {"content": True},
                },
            }],
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "plan.json"
            path.write_text(json.dumps(plan))
            original = fingerprint(path, "example", "test-key")
            self.assertRegex(original, r"^[a-f0-9]{64}$")
            self.assertNotEqual(original, fingerprint(path, "other", "test-key"))
            self.assertNotEqual(original, fingerprint(path, "example", "other-key"))
            path.write_text(json.dumps({**plan, "terraform_version": "1.13.12"}))
            self.assertNotEqual(original, fingerprint(path, "example", "test-key"))
            plan["resource_changes"][0]["change"]["after"]["content"] = "different-private"
            path.write_text(json.dumps(plan))
            self.assertNotEqual(original, fingerprint(path, "example", "test-key"))
            plan["resource_changes"][0]["change"]["after_unknown"] = {"content": True}
            path.write_text(json.dumps(plan))
            with self.assertRaises(PreviewError):
                fingerprint(path, "example", "test-key")

    def test_changed_outputs_bind_review_and_unresolved_outputs_hold(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/ci"))
        from plan_policy import rollout_policy

        output = {"actions": ["update"], "before": "old", "after": "new", "after_sensitive": True}
        plan = {"format_version": "1.2", "terraform_version": "1.13.11", "errored": False,
                "output_changes": {"endpoint": output}}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "plan.json"
            path.write_text(json.dumps(plan))
            original = fingerprint(path, "example", "test-key")
            output["after"] = "different"
            path.write_text(json.dumps(plan))
            self.assertNotEqual(original, fingerprint(path, "example", "test-key"))
            for actions, unknown in ((["update"], True), (["forget"], False)):
                with self.subTest(actions=actions):
                    output.update(actions=actions, after=None, after_unknown=unknown)
                    path.write_text(json.dumps(plan))
                    self.assertEqual(rollout_policy(plan), "blocked")
                    with self.assertRaisesRegex(PreviewError, "output"):
                        fingerprint(path, "example", "test-key")
