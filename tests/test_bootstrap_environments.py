import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/bootstrap/helper.py"
MANIFEST = str(ROOT / "tests/fixtures/client-manifest.json")
VARIABLES = {
    "CLOUDFLARE_API_TOKEN",
    "GITHUB_APP_ID",
    "GITHUB_APP_INSTALLATION_ID",
    "GITHUB_APP_PRIVATE_KEY_PEM",
    "R2_STATE_ACCESS_KEY_ID",
    "R2_STATE_SECRET_ACCESS_KEY",
    "TOFU_STATE_PASSPHRASE",
}
ITEMS = [
    {"id": "itemr2", "title": "Cloudflare - EX - OpenTofu State"},
    {"id": "itemcfread", "title": "Cloudflare - EX - OpenTofu Plan"},
    {"id": "itemcfwrite", "title": "Cloudflare - EX - OpenTofu Deploy"},
    {"id": "itemplan", "title": "GitHub App – EX OpenTofu Plan"},
    {"id": "itemdeploy", "title": "GitHub App – EX OpenTofu Deploy"},
    {"id": "itempass", "title": "OpenTofu — EX — State Encryption"},
]

# Answers `item list`, `read`, `environment secret list/create/edit`; logs every call.
FAKE_OP = r"""#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
stdin = "" if sys.stdin.isatty() else sys.stdin.read()
with open(os.environ["FAKE_OP_LOG"], "a") as log:
    log.write(json.dumps({"argv": argv, "stdin": stdin}) + "\n")
if argv[:2] == ["item", "list"]:
    print(os.environ["FAKE_OP_ITEMS"])
elif argv[0] == "read":
    ref = [a for a in argv[1:] if a.startswith("op://")][0]
    sys.stdout.write("secret-of:" + ref.split("/", 3)[3])
elif argv[:3] == ["environment", "secret", "list"]:
    print(json.dumps([{"name": "GITHUB_APP_ID", "concealed": True}]))
else:
    print("secret echoed back by op")
"""


def run_helper(*args, env=None):
    return subprocess.run(
        [sys.executable, str(HELPER), *args],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, env={**os.environ, "BOOTSTRAP_MANIFEST": MANIFEST, **(env or {})},
    )


class EnvironmentSyncTest(unittest.TestCase):
    def sync(self, role):
        directory = tempfile.mkdtemp()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", directory]))
        Path(directory, "op").write_text(FAKE_OP)
        Path(directory, "op").chmod(0o755)
        log = Path(directory, "op.log")
        log.touch()
        result = run_helper(
            "env-sync", role, "--vault-id", "vaultid", "--environment-id", "envid",
            env={
                "PATH": f"{directory}:{os.environ['PATH']}",
                "FAKE_OP_LOG": str(log),
                "FAKE_OP_ITEMS": json.dumps(ITEMS),
            },
        )
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        return result, calls

    def written(self, calls):
        values = {}
        for call in calls:
            argv = call["argv"]
            if argv[:2] == ["environment", "secret"] and argv[2] in ("create", "edit"):
                self.assertIn("-", argv)
                self.assertEqual(argv[argv.index("--environment") + 1], "envid")
                body = json.loads(call["stdin"])
                self.assertIs(body["concealed"], True)
                values[argv[3]] = (argv[2], body["value"])
        return values

    def test_plan_environment_gets_only_read_credentials(self):
        result, calls = self.sync("plan")
        self.assertEqual(result.returncode, 0, result.stderr)
        written = self.written(calls)
        self.assertEqual(set(written), VARIABLES)
        self.assertEqual(written["CLOUDFLARE_API_TOKEN"][1], "secret-of:itemcfread/credential")
        self.assertEqual(written["GITHUB_APP_PRIVATE_KEY_PEM"][1], "secret-of:itemplan/private_key")
        self.assertEqual(written["GITHUB_APP_ID"], ("edit", "secret-of:itemplan/app_id"))
        self.assertEqual(written["TOFU_STATE_PASSPHRASE"][1], "secret-of:itempass/password")
        reads = " ".join(" ".join(call["argv"]) for call in calls if call["argv"][0] == "read")
        self.assertNotIn("itemcfwrite", reads)
        self.assertNotIn("itemdeploy", reads)
        self.assertNotIn("secret-of", result.stdout + result.stderr)
        for call in calls:
            self.assertNotIn("secret-of", " ".join(call["argv"]))

    def test_deploy_environment_gets_write_credentials_and_shared_state_values(self):
        result, calls = self.sync("deploy")
        self.assertEqual(result.returncode, 0, result.stderr)
        written = self.written(calls)
        self.assertEqual(set(written), VARIABLES)
        self.assertEqual(written["CLOUDFLARE_API_TOKEN"][1], "secret-of:itemcfwrite/credential")
        self.assertEqual(written["GITHUB_APP_INSTALLATION_ID"][1], "secret-of:itemdeploy/installation_id")
        self.assertEqual(written["R2_STATE_SECRET_ACCESS_KEY"][1], "secret-of:itemr2/secret access key")

    def test_missing_vault_item_fails_before_writing(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", directory]))
        Path(directory, "op").write_text(FAKE_OP)
        Path(directory, "op").chmod(0o755)
        log = Path(directory, "op.log")
        log.touch()
        result = run_helper(
            "env-sync", "plan", "--vault-id", "vaultid", "--environment-id", "envid",
            env={
                "PATH": f"{directory}:{os.environ['PATH']}",
                "FAKE_OP_LOG": str(log),
                "FAKE_OP_ITEMS": json.dumps(ITEMS[:2]),
            },
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("GitHub App – EX OpenTofu Plan", result.stderr)
        self.assertNotIn('"environment", "secret", "create"', log.read_text())


KEY_LABEL = "RSA " + "PRIVATE KEY"
PEM = f"-----BEGIN {KEY_LABEL}-----\nTUlJRXBBSUJBQUtDQVFFQXRlc3Q=\n-----END {KEY_LABEL}-----"


def loaded_environment(**overrides):
    values = {
        "CLOUDFLARE_API_TOKEN": "plan-cloudflare-token",
        "GITHUB_APP_ID": "111",
        "GITHUB_APP_INSTALLATION_ID": "222",
        "GITHUB_APP_PRIVATE_KEY_PEM": PEM,
        "R2_STATE_ACCESS_KEY_ID": "r2-key",
        "R2_STATE_SECRET_ACCESS_KEY": "r2-secret",
        "TOFU_STATE_PASSPHRASE": "passphrase",
    }
    values.update(overrides)
    return {name: value for name, value in values.items() if value is not None}


class LoadedEnvironmentCheckTest(unittest.TestCase):
    def check(self, environment, *forbidden):
        base = {key: value for key, value in os.environ.items() if key not in VARIABLES}
        base["BOOTSTRAP_MANIFEST"] = MANIFEST
        args = ["check-env", "plan", "--app-id", "111"]
        for value in forbidden:
            args += ["--forbid-sha256", hashlib.sha256(value.encode()).hexdigest()]
        return subprocess.run(
            [sys.executable, str(HELPER), *args],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, env={**base, **environment},
        )

    def test_accepts_complete_plan_environment(self):
        result = self.check(loaded_environment(), "deploy-cloudflare-token")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("plan-cloudflare-token", result.stdout + result.stderr)

    def test_rejects_missing_credential(self):
        result = self.check(loaded_environment(TOFU_STATE_PASSPHRASE=None))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("TOFU_STATE_PASSPHRASE", result.stderr)

    def test_rejects_write_credential_in_plan_environment(self):
        result = self.check(
            loaded_environment(CLOUDFLARE_API_TOKEN="deploy-cloudflare-token"), "deploy-cloudflare-token"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CLOUDFLARE_API_TOKEN", result.stderr)
        self.assertNotIn("deploy-cloudflare-token", result.stdout + result.stderr)

    def test_rejects_a_write_credential_under_any_injected_name(self):
        for name, value in (
            ("EXTRA_CLOUDFLARE_TOKEN", "deploy-cloudflare-token"),
            ("DEPLOY_KEY", "deploy-private-key"),
            ("SOME_APP", "333"),
        ):
            with self.subTest(name=name):
                result = self.check(
                    loaded_environment(**{name: value}),
                    "deploy-cloudflare-token", "deploy-private-key", "333",
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(name, result.stderr)
                self.assertNotIn(value, result.stdout + result.stderr)

    def test_rejects_another_apps_identity(self):
        result = self.check(loaded_environment(GITHUB_APP_ID="999"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("GITHUB_APP_ID", result.stderr)

    def test_rejects_malformed_private_key(self):
        result = self.check(loaded_environment(GITHUB_APP_PRIVATE_KEY_PEM="not a key"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("GITHUB_APP_PRIVATE_KEY_PEM", result.stderr)


# Serves `item list` and `read`; `run --environment ID -- cmd` runs cmd with FAKE_OP_INJECT added.
FAKE_RUN_OP = r"""#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
if argv[:2] == ["item", "list"]:
    print(os.environ["FAKE_OP_ITEMS"])
elif argv[0] == "read":
    ref = [a for a in argv[1:] if a.startswith("op://")][0]
    sys.stdout.write("secret-of:" + ref.split("/", 3)[3])
elif argv[:2] == ["run", "--environment"]:
    if argv[2] != "planenv":
        sys.exit(1)
    env = {**os.environ, **json.loads(os.environ["FAKE_OP_INJECT"])}
    os.execvpe(argv[4], argv[4:], env)
elif argv[:2] == ["vault", "list"]:
    print("[]")
"""

SERVICE_ACCOUNT_ITEMS = ITEMS + [
    {"id": "itemplansa", "title": "Service Account Auth Token: EX OpenTofu Plan"},
    {"id": "itemdeploysa", "title": "Service Account Auth Token: EX OpenTofu Deploy"},
]


class VerifyEnvironmentTest(unittest.TestCase):
    def verify(self, **injected):
        directory = tempfile.mkdtemp()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", directory]))
        Path(directory, "op").write_text(FAKE_RUN_OP)
        Path(directory, "op").chmod(0o755)
        environment = loaded_environment(GITHUB_APP_ID="111", **injected)
        base = {key: value for key, value in os.environ.items() if key not in VARIABLES}
        base["BOOTSTRAP_MANIFEST"] = MANIFEST
        return subprocess.run(
            [sys.executable, str(HELPER), "verify-environment", "plan", "--vault-id", "vaultid",
             "--environment-id", "planenv", "--other-environment-id", "deployenv", "--app-id", "111"],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            env={**base, "PATH": f"{directory}:{os.environ['PATH']}",
                 "FAKE_OP_ITEMS": json.dumps(SERVICE_ACCOUNT_ITEMS), "FAKE_OP_INJECT": json.dumps(environment)},
        )

    def test_accepts_a_plan_environment_without_deploy_credentials(self):
        result = self.verify()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_any_deploy_write_credential(self):
        for field in ("itemcfwrite/credential", "itemdeploy/private_key", "itemdeploy/app_id"):
            with self.subTest(field=field):
                result = self.verify(EXTRA_VALUE="secret-of:" + field)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("EXTRA_VALUE", result.stderr)
                self.assertNotIn("secret-of", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
