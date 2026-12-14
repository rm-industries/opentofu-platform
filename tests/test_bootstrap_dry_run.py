"""Each wizard stage has a dry run: it prints the stage's steps with the manifest's names and runs nothing.

The expected output is in tests/fixtures/bootstrap-dry-run/. After a deliberate change to the wizard's wording,
regenerate it with BOOTSTRAP_UPDATE_GOLDEN=1 and review the diff before committing.
"""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
WIZARD = ROOT / "scripts/bootstrap/wizard.sh"
MANIFEST = ROOT / "tests/fixtures/client-manifest.json"
GOLDEN = ROOT / "tests/fixtures/bootstrap-dry-run"
STAGES = range(1, 4)

# Records any call to a tool that would change something.
RECORDER = "#!/bin/sh\necho \"$(basename \"$0\") $*\" >> \"$DRY_RUN_CALLS\"\nexit 1\n"


class DryRunTest(unittest.TestCase):
    def dry_run(self, *args):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        calls = Path(directory.name, "calls")
        for tool in ("op", "gh", "open", "xdg-open", "curl"):
            path = Path(directory.name, tool)
            path.write_text(RECORDER)
            path.chmod(0o700)
        state = Path(directory.name, "state")
        env = {key: value for key, value in os.environ.items() if not key.startswith("BOOTSTRAP_")}
        env.update(PATH=f"{directory.name}:{os.environ['PATH']}", DRY_RUN_CALLS=str(calls),
                   WIZARD_STATE_FILE=str(state))
        result = subprocess.run(["bash", str(WIZARD), "--manifest", str(MANIFEST), "--dry-run", *args],
                                capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertFalse(calls.exists(), calls.read_text() if calls.exists() else "")
        self.assertFalse(state.exists(), "a dry run wrote the state file")
        return result.stdout

    def test_each_stage_prints_its_steps_with_the_manifests_names(self):
        for stage in STAGES:
            with self.subTest(stage=stage):
                output = self.dry_run("--stage", str(stage))
                golden = GOLDEN / f"stage-{stage}.txt"
                if os.environ.get("BOOTSTRAP_UPDATE_GOLDEN"):
                    golden.parent.mkdir(exist_ok=True)
                    golden.write_text(output, encoding="utf-8")
                self.assertEqual(output, golden.read_text(encoding="utf-8"))

    def test_a_full_dry_run_prints_every_stage_in_order(self):
        output = self.dry_run()
        positions = [output.index(f"Stage {stage}/{len(STAGES)}") for stage in STAGES]
        self.assertEqual(positions, sorted(positions))

    def test_from_starts_the_dry_run_at_a_stage(self):
        output = self.dry_run("--from", "2")
        self.assertNotIn("Stage 1/3", output)
        self.assertIn("Stage 2/3", output)
        self.assertIn("Stage 3/3", output)

    def test_no_stage_creates_the_control_planes_credentials(self):
        # The control plane creates the state bucket, its token and the Cloudflare read and write tokens, and the
        # operator's op script files them; the wizard only checks the vault holds them.
        output = self.dry_run()
        for text in ("Create bucket", "Create Token", "Create Account API token", "Paste the read token",
                     "Paste the Access Key ID"):
            with self.subTest(text=text):
                self.assertNotIn(text, output)

    def test_a_live_run_cannot_pick_a_stage_and_a_start(self):
        for args in (("--stage", "2", "--from", "1"), ("--stage", "9")):
            with self.subTest(args=args):
                result = subprocess.run(["bash", str(WIZARD), "--manifest", str(MANIFEST), *args],
                                        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
                self.assertEqual(result.returncode, 2)


# A signed-in op that knows the two App items, and a gh that sees both Apps installed on all repositories.
LIVE_OP = r"""#!/bin/sh
echo "op $*" >> "$LIVE_CALLS"
case "$1 $2" in
  "item list") echo '[{"id": "itemplanapp", "title": "GitHub App - EX OpenTofu Plan"},
                     {"id": "itemdeployapp", "title": "GitHub App - EX OpenTofu Deploy"}]' ;;
esac
exit 0
"""
LIVE_GH = r"""#!/bin/sh
echo "gh $*" >> "$LIVE_CALLS"
case "$*" in
  *installations*) echo "77 all" ;;
esac
exit 0
"""
VAULT_ID = "abcdefghijklmnopqrstuvwxyz"


class LiveStageTest(unittest.TestCase):
    def test_a_live_run_can_run_exactly_one_stage(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for name, script in (("op", LIVE_OP), ("gh", LIVE_GH)):
            path = Path(directory.name, name)
            path.write_text(script)
            path.chmod(0o700)
        state = Path(directory.name, "state")
        state.write_text(f"VAULT_ID='{VAULT_ID}'\nPLAN_APP_ID='11'\nPLAN_APP_SLUG='ex-opentofu-plan'\n"
                         "DEPLOY_APP_ID='12'\nDEPLOY_APP_SLUG='ex-opentofu-deploy'\n")
        calls = Path(directory.name, "calls")
        env = {key: value for key, value in os.environ.items() if not key.startswith("BOOTSTRAP_")}
        env.update(PATH=f"{directory.name}:{os.environ['PATH']}", LIVE_CALLS=str(calls),
                   WIZARD_STATE_FILE=str(state), BOOTSTRAP_VAULT_ID=VAULT_ID)
        result = subprocess.run(["bash", str(WIZARD), "--manifest", str(MANIFEST), "--stage", "1"],
                                capture_output=True, text=True, stdin=subprocess.DEVNULL, env=env, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"Stage 1/{len(STAGES)} · GitHub Apps", result.stdout)
        for other in set(STAGES) - {1}:
            self.assertNotIn(f"Stage {other}/", result.stdout)
        saved = state.read_text()
        self.assertIn("STAGE_1_DONE='1'", saved)
        self.assertNotIn("STAGE_2_DONE", saved)
        self.assertIn("PLAN_INSTALLATION_ID='77'", saved)
        self.assertIn("DEPLOY_INSTALLATION_ID='77'", saved)
        self.assertIn("op item edit itemdeployapp", calls.read_text())

if __name__ == "__main__":
    unittest.main()
