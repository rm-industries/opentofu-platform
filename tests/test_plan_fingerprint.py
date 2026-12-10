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
            plan["resource_changes"][0]["change"]["after"]["content"] = "different-private"
            path.write_text(json.dumps(plan))
            self.assertNotEqual(original, fingerprint(path, "example", "test-key"))
            plan["resource_changes"][0]["change"]["after_unknown"] = {"content": True}
            path.write_text(json.dumps(plan))
            with self.assertRaises(PreviewError):
                fingerprint(path, "example", "test-key")
