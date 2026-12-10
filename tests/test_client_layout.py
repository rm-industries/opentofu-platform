"""The reusable workflows check out the platform beside the client repository. The platform's scripts then read
the client's registry and configuration from the working directory, or from OPENTOFU_CLIENT_ROOT, never from the
platform checkout itself."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
CLIENT_CONFIG = {"zone": "example.net"}
REGISTRY = {
    "example-zone": {
        "root": "stacks/cloudflare/zone/example.net",
        "state_identity": "cloudflare-zone-example-net",
        "credential_profile": "cloudflare-zone",
    },
}


class ClientLayoutTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name).resolve()
        self.client = self.workspace / "client"
        (self.client / REGISTRY["example-zone"]["root"]).mkdir(parents=True)
        (self.client / "opentofu-stacks.json").write_text(json.dumps(REGISTRY))
        (self.client / "opentofu-client.json").write_text(json.dumps(CLIENT_CONFIG))
        self.env = {key: value for key, value in os.environ.items()
                    if key not in {"OPENTOFU_CLIENT_ROOT", "OPENTOFU_CLIENT_CONFIG"}}

    def select(self, cwd, **env):
        output = self.workspace / "output"
        result = subprocess.run(
            [sys.executable, ROOT / ".github/ci/stacks.py"], cwd=cwd, capture_output=True, text=True,
            env={**self.env, "GITHUB_OUTPUT": str(output), **env},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        output.unlink()
        return [stack["id"] for stack in json.loads(outputs["matrix"])["include"]]

    def zone(self, cwd, **env):
        program = "import stack_profiles; print(stack_profiles.client_config()['zone'])"
        result = subprocess.run(
            [sys.executable, "-c", program], cwd=cwd, capture_output=True, text=True,
            env={**self.env, "PYTHONPATH": str(ROOT / "scripts"), **env},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_the_registry_comes_from_the_client_working_directory(self):
        self.assertEqual(self.select(self.client), ["example-zone"])

    def test_the_registry_comes_from_the_named_client_root(self):
        self.assertEqual(self.select(self.workspace, OPENTOFU_CLIENT_ROOT=str(self.client)), ["example-zone"])

    def test_the_client_configuration_comes_from_the_client_working_directory(self):
        self.assertEqual(self.zone(self.client), "example.net")

    def test_the_client_configuration_comes_from_the_named_client_root(self):
        self.assertEqual(self.zone(self.workspace, OPENTOFU_CLIENT_ROOT=str(self.client)), "example.net")

    def test_both_readers_resolve_the_client_root_when_called_not_when_imported(self):
        sys.path[:0] = [str(ROOT / ".github/ci"), str(ROOT / "scripts")]
        self.addCleanup(lambda: [sys.path.remove(path) for path in (str(ROOT / ".github/ci"), str(ROOT / "scripts"))])
        import stack_profiles
        import stacks

        self.assertIs(stacks.client_root, stack_profiles.client_root)
        with patch.dict(os.environ, {"OPENTOFU_CLIENT_ROOT": str(self.client)}):
            os.environ.pop("OPENTOFU_CLIENT_CONFIG", None)
            self.assertEqual(stack_profiles.client_root(), self.client)
            self.assertEqual(list(stacks.load_stacks()), ["example-zone"])
            self.assertEqual(stack_profiles.client_config()["zone"], "example.net")

    def test_stack_scripts_run_platform_code_against_the_client_stack(self):
        # A stand-in OpenTofu wrapper records which stack it planned. The script must find it in the platform
        # checkout while the stack root resolves in the client.
        platform = self.workspace / "platform"
        (platform / ".github/ci").mkdir(parents=True)
        (platform / "scripts").mkdir()
        for name in ("generate-stack-plan.sh", "verify-stack.sh"):
            (platform / ".github/ci" / name).write_text((ROOT / ".github/ci" / name).read_text())
        (platform / ".github/ci/post_merge_plan.py").write_text("print('classified')\n")
        wrapper = platform / "scripts/run-private-tofu-plan.sh"
        wrapper.write_text('#!/usr/bin/env bash\ncd "$1" && pwd -P > "$RECORD"\n')
        wrapper.chmod(0o755)
        for name in ("generate-stack-plan.sh", "verify-stack.sh"):
            with self.subTest(name):
                record = self.workspace / "record"
                result = subprocess.run(
                    ["bash", platform / ".github/ci" / name], cwd=self.client, capture_output=True, text=True,
                    env={**self.env, "RECORD": str(record), "RUNNER_TEMP": str(self.workspace),
                         "GITHUB_STEP_SUMMARY": str(self.workspace / "summary"),
                         "STACK_ROOT": REGISTRY["example-zone"]["root"]},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("classified", result.stdout)
                self.assertEqual(record.read_text().strip(), str(self.client / REGISTRY["example-zone"]["root"]))


if __name__ == "__main__":
    unittest.main()
