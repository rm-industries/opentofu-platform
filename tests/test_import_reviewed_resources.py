"""Adoption imports against disposable local state, using OpenTofu's built-in terraform_data resource."""

import os
from pathlib import Path
import shutil
import subprocess
import json
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/import-reviewed-resources.sh"

CONFIG = """
resource "terraform_data" "first" {}
resource "terraform_data" "second" {}
module "nested" {
  source = "./nested"
}
"""

# Counts every OpenTofu command that reads state, then runs the real binary.
COUNTING_TOFU = """#!/usr/bin/env bash
for arg in "$@"; do
  case "$arg" in
    show | state) echo "$arg" >> "$TOFU_READ_LOG" ;;
  esac
done
exec "$REAL_TOFU" "$@"
"""


@unittest.skipUnless(shutil.which("tofu"), "OpenTofu is not installed")
class ImportReviewedResourcesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.stack = self.directory / "stack"
        (self.stack / "nested").mkdir(parents=True)
        (self.stack / "main.tf").write_text(CONFIG)
        (self.stack / "nested/main.tf").write_text('resource "terraform_data" "third" {}\n')
        bin_dir = self.directory / "bin"
        bin_dir.mkdir()
        (bin_dir / "tofu").write_text(COUNTING_TOFU)
        (bin_dir / "tofu").chmod(0o700)
        self.read_log = self.directory / "reads.log"
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "REAL_TOFU": shutil.which("tofu"),
            "TOFU_READ_LOG": str(self.read_log),
        }
        self.tofu("init", "-input=false", "-no-color")

    def tofu(self, *args):
        result = subprocess.run(
            [os.environ.get("REAL_TOFU") or shutil.which("tofu"), f"-chdir={self.stack}", *args],
            capture_output=True, text=True, env=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def adopt(self, operation, manifest):
        (self.stack / "imports.txt").write_text(manifest)
        self.read_log.write_text("")
        return subprocess.run(
            ["bash", str(SCRIPT), str(self.stack), operation], capture_output=True, text=True, env=self.env,
        )

    MANIFEST = (
        "terraform_data.first first-id\n"
        "terraform_data.second zone-id/second-id\n"
        "module.nested.terraform_data.third third-id\n"
    )

    def test_imports_every_reviewed_resource_and_verifies_zero_changes(self):
        result = self.adopt("import", self.MANIFEST)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("3 reviewed resources", result.stdout)

    def test_rerun_accepts_addresses_already_bound_to_their_reviewed_ids(self):
        self.assertEqual(self.adopt("import", self.MANIFEST).returncode, 0)
        result = self.adopt("plan", self.MANIFEST)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_accepts_a_composite_import_id_whose_last_part_is_the_state_id(self):
        self.tofu("import", "-input=false", "-no-color", "terraform_data.second", "second-id")
        result = self.adopt("import", self.MANIFEST)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_an_address_that_holds_a_different_object(self):
        self.tofu("import", "-input=false", "-no-color", "terraform_data.first", "someone-elses-id")
        for operation in ("plan", "import"):
            with self.subTest(operation=operation):
                result = self.adopt(operation, self.MANIFEST)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("terraform_data.first", result.stderr)

    def test_plan_fails_when_a_reviewed_resource_is_not_in_state(self):
        result = self.adopt("plan", self.MANIFEST)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing from state", result.stderr)

    def test_rejects_one_import_id_listed_twice_for_the_same_resource_type(self):
        result = self.adopt("import", self.MANIFEST + "terraform_data.second first-id\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Duplicate", result.stderr)

    def test_reads_state_at_most_once_before_and_once_after_importing(self):
        result = self.adopt("import", self.MANIFEST)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLessEqual(len(self.read_log.read_text().split()), 2)


# Answers show with the state in $STATE_JSON and every other command with success.
STUB_TOFU = """#!/usr/bin/env bash
for arg in "$@"; do
  if [[ "$arg" == show ]]; then cat "$STATE_JSON"; exit 0; fi
  if [[ "$arg" == import ]]; then exit 1; fi
done
"""


class RepositoryNameBindingTest(unittest.TestCase):
    """GitHub Pages imports by repository name but stores the numeric repository ID."""

    TYPES = ("github_repository_pages",)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        bin_dir = self.directory / "bin"
        bin_dir.mkdir()
        (bin_dir / "tofu").write_text(STUB_TOFU)
        (bin_dir / "tofu").chmod(0o700)
        self.state = self.directory / "state.json"
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "STATE_JSON": str(self.state)}

    def adopt(self, resource_type, repository):
        # The repository and its repository-level setting share the repository name as import ID.
        (self.directory / "imports.txt").write_text(
            "github_repository.website example.github.io\n"
            f"{resource_type}.website example.github.io\n"
        )
        resources = [
            {
                "address": "github_repository.website", "mode": "managed", "type": "github_repository",
                "values": {"id": "example.github.io"},
            },
            {
                "address": f"{resource_type}.website", "mode": "managed", "type": resource_type,
                "values": {"id": "123456789", "repository": repository},
            },
        ]
        self.state.write_text(json.dumps({"values": {"root_module": {"resources": resources}}}))
        return subprocess.run(
            ["bash", str(SCRIPT), str(self.directory), "plan"], capture_output=True, text=True, env=self.env,
        )

    def test_binds_through_the_repository_name(self):
        for resource_type in self.TYPES:
            with self.subTest(resource_type):
                result = self.adopt(resource_type, "example.github.io")
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_a_setting_of_a_different_repository(self):
        for resource_type in self.TYPES:
            with self.subTest(resource_type):
                result = self.adopt(resource_type, "someone-else")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"{resource_type}.website", result.stderr)


if __name__ == "__main__":
    unittest.main()
