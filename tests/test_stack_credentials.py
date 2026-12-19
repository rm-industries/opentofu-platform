import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


WRAPPER = Path(__file__).resolve().parents[1] / ".github/ci/with-stack-credentials.sh"

# The fake op binary stands in for one 1Password Environment per role. Each
# Environment uses the same variable names, and the role decides the values.
FAKE_OP = r'''#!/bin/bash
[[ "$1 $2 $3 $4" == "run --environment $EXPECTED_ENVIRONMENT --" ]] || exit 90
for name in R2_STATE_ACCESS_KEY_ID R2_STATE_SECRET_ACCESS_KEY TOFU_STATE_PASSPHRASE CLOUDFLARE_API_TOKEN \
            GITHUB_APP_ID GITHUB_APP_INSTALLATION_ID GITHUB_APP_PRIVATE_KEY_PEM \
            AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN TF_VAR_shared_state_passphrase \
            GH_TOKEN GITHUB_TOKEN; do
  [[ -z "${!name:-}" ]] || exit 91
done
if [[ "$OMIT" == locked ]]; then echo private-error >&2; exec sleep 3; fi
shift 4
role=${EXPECTED_ENVIRONMENT#ex-ci-}
pem() { printf -- "-----BEGIN %s-----%s-----END %s-----" "PRIVATE KEY" "$1" "PRIVATE KEY"; }
export R2_STATE_ACCESS_KEY_ID=state-key R2_STATE_SECRET_ACCESS_KEY=state-secret TOFU_STATE_PASSPHRASE=fixture-passphrase
if [[ -n "$B2_STATE_ENDPOINT" && "$CREDENTIAL_PROFILE" == example ]]; then
  export B2_STATE_ACCESS_KEY_ID=b2-key B2_STATE_SECRET_ACCESS_KEY=b2-secret
fi
if [[ "$CREDENTIAL_PROFILE" == example ]]; then export SERVICE_TOKEN="service-$role" PRIVATE_DEPLOY_TOKEN=forbidden TF_CLI_ARGS=forbidden; fi
export CLOUDFLARE_API_TOKEN="cloudflare-$role" GITHUB_APP_ID="app-$role" GITHUB_APP_INSTALLATION_ID="installation-$role"
if [[ "$role" == plan ]]; then export GITHUB_APP_PRIVATE_KEY_PEM="$(pem cGxhbg==)"; fi
if [[ "$role" == deploy ]]; then export GITHUB_APP_PRIVATE_KEY_PEM="$(pem ZGVwbG95)"; fi
if [[ "$FAKE_REPOSITORY_INPUTS" == yes ]]; then export FIRST_TOKEN="first-$role" SECOND_TOKEN="second-$role" MIRROR_TOKEN="mirror-$role"; fi
if [[ -n "${OMIT:-}" ]]; then unset "$OMIT"; fi
exec "$@"
'''

# The command stands in for OpenTofu and prints only names and non-secret fixture values.
PROBE = r'''
for name in GITLAB_TOKEN MIRROR_TOKEN FIRST_TOKEN SECOND_TOKEN TF_VAR_first TF_VAR_second OPENTOFU_CREDENTIALS B2_STATE_ACCESS_KEY_ID B2_STATE_SECRET_ACCESS_KEY EXAMPLE_TOKEN SERVICE_TOKEN PRIVATE_DEPLOY_TOKEN TF_CLI_ARGS OP_SERVICE_ACCOUNT_TOKEN GH_TOKEN GITHUB_TOKEN AWS_SESSION_TOKEN R2_STATE_ACCESS_KEY_ID \
            R2_STATE_SECRET_ACCESS_KEY TOFU_STATE_PASSPHRASE GITHUB_APP_ID GITHUB_APP_INSTALLATION_ID \
            GITHUB_APP_PRIVATE_KEY_PEM CLOUDFLARE_API_TOKEN TF_VAR_cloudflare_zone_id TF_VAR_cloudflare_account_id \
            TF_VAR_github_app_id TF_VAR_github_app_installation_id TF_VAR_github_app_private_key \
            ORGANIZATION_BILLING_EMAIL TF_VAR_billing_email TF_VAR_state_passphrase; do
  if [[ -n "${!name:-}" ]]; then printf '%s=%s\0' "$name" "${!name}"; fi
done
printf 'AWS_ACCESS_KEY_ID=%s\0AWS_SECRET_ACCESS_KEY=%s\0AWS_ENDPOINT_URL_S3=%s\0AWS_REGION=%s\0' \
  "$AWS_ACCESS_KEY_ID" "$AWS_SECRET_ACCESS_KEY" "$AWS_ENDPOINT_URL_S3" "$AWS_REGION"
printf 'TF_VAR_shared_state_passphrase=%s\0' "$TF_VAR_shared_state_passphrase"
'''

# The registered stack each profile's tests run as. Only the organization stack receives the billing email.
STACK_IDS = {
    "cloudflare-zone": "example-zone",
    "github-repositories": "github-repositories",
    "website-hosting": "example-website",
}
ORGANIZATION_STACK = "github-organization"

STATE = {
    "AWS_ACCESS_KEY_ID": "state-key",
    "AWS_SECRET_ACCESS_KEY": "state-secret",
    "AWS_ENDPOINT_URL_S3": "https://fixture-account.r2.cloudflarestorage.com",
    "AWS_REGION": "auto",
    "TF_VAR_shared_state_passphrase": "fixture-passphrase",
}


class StackCredentialsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        op = Path(directory.name, "op")
        op.write_text(FAKE_OP)
        op.chmod(0o700)
        self.env = {
            **os.environ, "PATH": directory.name + ":" + os.environ["PATH"],
            "CREDENTIAL_SOURCE": "onepassword-service-account",
            "OP_SERVICE_ACCOUNT_TOKEN": "service-account-token",
            "R2_STATE_ENDPOINT": "https://fixture-account.r2.cloudflarestorage.com",
            "R2_STATE_REGION": "auto",
            "TF_VAR_cloudflare_zone_id": "fixture-zone",
            "TF_VAR_cloudflare_account_id": "fixture-account",
            "ORGANIZATION_BILLING_EMAIL": "billing@example.com",
            # Inherited credentials that must never reach OpenTofu.
            "AWS_ACCESS_KEY_ID": "inherited-key", "AWS_SECRET_ACCESS_KEY": "inherited-secret",
            "AWS_SESSION_TOKEN": "inherited-session", "CLOUDFLARE_API_TOKEN": "inherited-cloudflare",
            "GITHUB_APP_ID": "inherited-app", "GITHUB_APP_PRIVATE_KEY_PEM": "inherited-pem",
            "TF_VAR_shared_state_passphrase": "inherited-passphrase",
            "GH_TOKEN": "workflow-token", "GITHUB_TOKEN": "workflow-token",
            "TF_VAR_billing_email": "inherited-billing",
        }

    def load(self, profile, role, **overrides):
        environment = {"read": "ex-ci-plan", "write": "ex-ci-deploy"}.get(role, "ex-ci-plan")
        env = {**self.env, "CREDENTIAL_PROFILE": profile, "OP_ENVIRONMENT_ID": environment,
               "EXPECTED_ENVIRONMENT": environment, "STACK_ID": STACK_IDS.get(profile), **overrides}
        env = {key: value for key, value in env.items() if value is not None}
        result = subprocess.run(["bash", str(WRAPPER), role, "bash", "-c", PROBE],
                                env=env, capture_output=True, text=True)
        return result, dict(item.split("=", 1) for item in result.stdout.split("\0") if item)

    def write_profile(self, destination="EXAMPLE_TOKEN", source="SERVICE_TOKEN", settings=None):
        config = Path(self.env["PATH"].split(":")[0], "opentofu-client.json")
        config.write_text(json.dumps({"credential_profiles": {"example": {
            "plan_environment": "example-plan", "apply_environment": "example-apply",
            "variables": {destination: source}, **(settings or {}),
        }}}))
        return config

    def mapped(self, destination="EXAMPLE_TOKEN", role="read", inputs=None, settings=None, source="SERVICE_TOKEN", **overrides):
        if inputs is not None:
            settings = {**(settings or {}), "inputs": inputs}
        config = self.write_profile(destination, source, settings)
        return self.load("example", role, STACK_ID="example-site", OPENTOFU_CLIENT_CONFIG=str(config),
                         **overrides)

    def test_allowed_stack_credentials_require_exact_metadata(self):
        binding = {"root": "stacks/site", "state_identity": "site"}
        metadata = {"STACK_ROOT": "stacks/site", "STATE_IDENTITY": "site"}
        settings = {"allowed_stacks": {"example-site": binding}}
        result, seen = self.mapped(settings=settings, **metadata)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(seen["EXAMPLE_TOKEN"], "service-plan")
        for change in ({"STACK_ROOT": "stacks/other"}, {"STACK_DIR": "stacks/other"},
                       {"STATE_IDENTITY": "other"}, {"STATE_IDENTITY": ""}):
            result, seen = self.mapped(settings=settings, **{**metadata, **change})
            self.assertNotEqual(result.returncode, 0, change)
            self.assertEqual(seen, {})

    def test_invalid_allowed_stacks_fail_closed(self):
        binding = {"root": "stacks/site", "state_identity": "site"}
        for allowed in (None, [], {}, {"other": binding}, {"example-site": None},
                        {"example-site": {**binding, "extra": True}},
                        {"example-site": binding, "other": {**binding, "state_identity": 1}}):
            result, seen = self.mapped(settings={"allowed_stacks": allowed},
                                       STACK_ROOT="stacks/site", STATE_IDENTITY="site")
            self.assertNotEqual(result.returncode, 0, allowed)
            self.assertEqual(seen, {})

    def test_state_alias_uses_the_role_state_secret(self):
        for role in ("read", "write"):
            result, seen = self.mapped(role=role, settings={"state_passphrase_alias": "TF_VAR_state_passphrase"},
                                       TF_VAR_state_passphrase="stale")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(seen["TF_VAR_state_passphrase"], "fixture-passphrase")
            self.assertNotIn("fixture-passphrase", result.stderr)

    def test_state_alias_rejects_other_targets_and_missing_or_remapped_secrets(self):
        for options in (
            {"settings": {"state_passphrase_alias": "TF_VAR_other"}},
            {"settings": {"state_passphrase_alias": "TF_VAR_state_passphrase"}, "OMIT": "TOFU_STATE_PASSPHRASE"},
            {"source": "TOFU_STATE_PASSPHRASE"},
        ):
            result, seen = self.mapped(**options)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(seen, {})
            self.assertNotIn("fixture-passphrase", result.stderr)

    @unittest.skipUnless(shutil.which("tofu"), "requires OpenTofu")
    def test_alias_reads_existing_encrypted_state_without_changes(self):
        root = Path(self.env["PATH"].split(":")[0])
        config = root / "opentofu-client.json"
        (root / "main.tf").write_text('''
variable "shared_state_passphrase" {
  sensitive = true
}
terraform {
  encryption {
    key_provider "pbkdf2" "existing" {
      passphrase = var.shared_state_passphrase
    }
    method "aes_gcm" "existing" {
      keys = key_provider.pbkdf2.existing
    }
    state {
      method   = method.aes_gcm.existing
      enforced = true
    }
  }
}
resource "terraform_data" "example" {
  input = "example-site"
}
''')
        env = {**self.env, "OPENTOFU_CLIENT_CONFIG": str(config), "CREDENTIAL_PROFILE": "example",
               "STACK_ID": "example-site"}
        for role, args in (("write", ["apply", "-auto-approve"]), ("read", ["plan", "-detailed-exitcode"]),
                           ("write", ["plan", "-detailed-exitcode"])):
            alias = args[0] == "plan"
            settings = {"state_passphrase_alias": "TF_VAR_state_passphrase"} if alias else {}
            self.write_profile(settings=settings)
            if alias:
                tf = root / "main.tf"
                tf.write_text(tf.read_text().replace("shared_state_passphrase", "state_passphrase"))
            environment = "ex-ci-plan" if role == "read" else "ex-ci-deploy"
            result = subprocess.run(["bash", str(WRAPPER), role, "tofu", *args, "-input=false", "-no-color"],
                                    cwd=root, capture_output=True, text=True,
                                    env={**env, "OP_ENVIRONMENT_ID": environment, "EXPECTED_ENVIRONMENT": environment})
            self.assertNotIn("fixture-passphrase", result.stdout + result.stderr)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("encrypted_data", json.loads((root / "terraform.tfstate").read_text()))

    def test_trusted_zone_is_scoped_to_the_selected_role(self):
        for role, environment in (("read", "plan"), ("write", "deploy")):
            result, seen = self.mapped(role=role, inputs=["TF_VAR_cloudflare_zone_id"],
                                       TF_VAR_cloudflare_zone_id=environment)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(seen, {**STATE, "EXAMPLE_TOKEN": f"service-{environment}",
                                    "TF_VAR_cloudflare_zone_id": environment})

    def test_missing_trusted_zone_stops_before_provider(self):
        for role in ("read", "write"):
            result, seen = self.mapped(role=role, inputs=["TF_VAR_cloudflare_zone_id"],
                                       TF_VAR_cloudflare_zone_id="")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("TF_VAR_cloudflare_zone_id", result.stderr)
            self.assertEqual(seen, {})

    def test_trusted_inputs_cannot_import_controls_or_credentials(self):
        for key in ("TF_CLI_ARGS", "SERVICE_TOKEN", "TF_VAR_shared_state_passphrase",
                    "TF_VAR_billing_email", "TF_VAR_cloudflare_zone_id"):
            result, seen = self.mapped("TF_VAR_cloudflare_zone_id", inputs=[key])
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(seen, {})

    def test_builtin_cannot_bypass_invalid_profile_registration(self):
        config = Path(self.env["PATH"].split(":")[0], "opentofu-client.json")
        config.write_text(json.dumps({"credential_profiles": {"cloudflare-zone": {}}}))
        result, seen = self.load("cloudflare-zone", "read", OPENTOFU_CLIENT_CONFIG=str(config))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(seen, {})

    def test_provider_receives_only_mapped_plan_input_and_state(self):
        result, seen = self.mapped()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(seen, {**STATE, "EXAMPLE_TOKEN": "service-plan"})

    def test_github_environment_supplies_only_mapped_inputs(self):
        values = {"SERVICE_TOKEN": "service-plan", "R2_STATE_ACCESS_KEY_ID": "state-key",
                  "R2_STATE_SECRET_ACCESS_KEY": "state-secret", "TOFU_STATE_PASSPHRASE": "fixture-passphrase",
                  "TF_CLI_ARGS": "forbidden", "PRIVATE_DEPLOY_TOKEN": "forbidden"}
        result, seen = self.mapped(CREDENTIAL_SOURCE="github-environment",
                                   OPENTOFU_CREDENTIALS=json.dumps(values))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(seen, {**STATE, "EXAMPLE_TOKEN": "service-plan"})

    def test_locked_service_account_times_out_without_exposing_cli_errors(self):
        result, seen = self.load("cloudflare-zone", "read", OMIT="locked", OP_LOAD_TIMEOUT="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(seen, {})
        self.assertIn("timed out", result.stderr)
        self.assertNotIn("private-error", result.stderr)

    def test_missing_github_values_never_use_op_or_inherited_secrets(self):
        for secret in (None, "private-invalid", '{"SERVICE_TOKEN":"private-token"}', '["private"]'):
            result, seen = self.mapped(CREDENTIAL_SOURCE="github-environment", OPENTOFU_CREDENTIALS=secret,
                                       SERVICE_TOKEN="inherited")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(seen, {})
            self.assertNotIn("private", result.stderr)

    def test_mapped_provider_with_b2_state(self):
        endpoint = "https://s3.example.com"
        result, seen = self.mapped(R2_STATE_ENDPOINT=None, R2_STATE_REGION=None,
                                   B2_STATE_ENDPOINT=endpoint, B2_STATE_REGION="us-west-004")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(seen, {
            **STATE, "EXAMPLE_TOKEN": "service-plan", "AWS_ENDPOINT_URL_S3": endpoint,
            "AWS_REGION": "us-west-004", "AWS_ACCESS_KEY_ID": "b2-key", "AWS_SECRET_ACCESS_KEY": "b2-secret",
        })

    def test_mapping_rejects_execution_controls_and_invalid_names(self):
        for name in ("PATH", "BASH_ENV", "TF_CLI_ARGS", "AWS_ACCESS_KEY_ID", "GITHUB_TOKEN",
                     "LD_PRELOAD", "PYTHONPATH", "BAD-NAME", "TF_VAR_shared_state_passphrase", "TF_VAR_state_passphrase"):
            with self.subTest(name=name):
                result, seen = self.mapped(name)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(seen, {})
                self.assertNotIn("service-plan", result.stderr)

    def test_missing_provider_secret_cannot_fall_back_to_inherited_value(self):
        result, seen = self.mapped(OMIT="SERVICE_TOKEN", SERVICE_TOKEN="inherited")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(seen, {})

    def test_cloudflare_zone_roles_see_only_their_own_token_and_state(self):
        for role, environment in (("read", "plan"), ("write", "deploy")):
            with self.subTest(role=role):
                result, seen = self.load("cloudflare-zone", role)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(seen, {
                    **STATE, "CLOUDFLARE_API_TOKEN": f"cloudflare-{environment}",
                    "TF_VAR_cloudflare_zone_id": "fixture-zone",
                })

    def github_config(self, **variables):
        self.env["FAKE_REPOSITORY_INPUTS"] = "yes"
        config = Path(self.env["PATH"].split(":")[0], "opentofu-client.json")
        config.write_text(json.dumps({"github_repository_variables": variables}))
        return str(config)

    def test_bound_repository(self):
        config = Path(self.github_config(
            TF_VAR_first="FIRST_TOKEN",
            TF_VAR_second="SECOND_TOKEN",
            GITLAB_TOKEN="MIRROR_TOKEN",
        ))
        root = config.parent
        stacks = {}
        for name in ("example-repositories", ORGANIZATION_STACK, "github-repositories", "other"):
            (root / "stacks" / name).mkdir(parents=True)
            stacks[name] = {"root": "stacks/" + name, "state_identity": name,
                            "credential_profile": "cloudflare-zone" if name == "other" else "github-repositories"}
        (root / "opentofu-stacks.json").write_text(json.dumps(stacks))
        data = json.loads(config.read_text())
        self.env.update(OPENTOFU_CLIENT_ROOT=str(root), OPENTOFU_CLIENT_CONFIG=str(config),
                        GITLAB_TOKEN="inherited")
        for name in ("missing", ORGANIZATION_STACK, "other", None):
            config.write_text(json.dumps({**data, "github_repository_stack": name}))
            result, seen = self.load("github-repositories", "read", STACK_ID="example-repositories",
                                     STACK_ROOT="stacks/example-repositories")
            self.assertNotEqual(result.returncode, 0, name)
            self.assertEqual(seen, {})
        name = "example-repositories"
        config.write_text(json.dumps({**data, "github_repository_stack": name}))
        registry = root / "opentofu-stacks.json"
        for field in ("root", "state_identity"):
            alias = {**stacks[name], field: stacks[ORGANIZATION_STACK][field]}
            registry.write_text(json.dumps({**stacks, name: alias}))
            result, seen = self.load("github-repositories", "read", STACK_ID=name, STACK_ROOT=alias["root"])
            self.assertNotEqual(result.returncode, 0, field)
            self.assertEqual(seen, {})
        registry.write_text(json.dumps(stacks))
        path = stacks[name]["root"]
        for metadata in ({}, {"STACK_DIR": "stacks/other"},
                         {"STACK_ROOT": path, "STACK_DIR": "stacks/other"},
                         {"STACK_ROOT": "stacks/other", "STACK_DIR": path}):
            result, seen = self.load("github-repositories", "read", STACK_ID=name, **metadata)
            self.assertNotEqual(result.returncode, 0, metadata)
            self.assertEqual(seen, {})
        for profile, path in (("cloudflare-zone", "stacks/example-repositories"),
                              ("github-repositories", "stacks/other")):
            result, seen = self.load(profile, "read", STACK_ID=name, STACK_ROOT=path)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(seen, {})
        for role, store, key in (("read", "plan", "cGxhbg=="), ("write", "deploy", "ZGVwbG95")):
            result, seen = self.load("github-repositories", role, STACK_ID=name, STACK_ROOT=stacks[name]["root"])
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(seen, {
                **STATE, "TF_VAR_first": f"first-{store}", "TF_VAR_second": f"second-{store}",
                "GITLAB_TOKEN": f"mirror-{store}", "TF_VAR_github_app_id": f"app-{store}",
                "TF_VAR_github_app_installation_id": f"installation-{store}",
                "TF_VAR_github_app_private_key": f"-----BEGIN PRIVATE KEY-----\n{key}\n-----END PRIVATE KEY-----",  # gitleaks:allow
            })
            values = {
                "GITHUB_APP_ID": f"app-{store}", "GITHUB_APP_INSTALLATION_ID": f"installation-{store}",
                "GITHUB_APP_PRIVATE_KEY_PEM": f"-----BEGIN PRIVATE KEY-----{key}-----END PRIVATE KEY-----",  # gitleaks:allow
                "R2_STATE_ACCESS_KEY_ID": "state-key", "R2_STATE_SECRET_ACCESS_KEY": "state-secret",
                "TOFU_STATE_PASSPHRASE": "fixture-passphrase", "FIRST_TOKEN": f"first-{store}",
                "SECOND_TOKEN": f"second-{store}", "MIRROR_TOKEN": f"mirror-{store}",
                "PRIVATE_DEPLOY_TOKEN": "forbidden",
            }
            result, github_seen = self.load("github-repositories", role, STACK_ID=name, STACK_DIR=stacks[name]["root"],
                                            CREDENTIAL_SOURCE="github-environment",
                                            OPENTOFU_CREDENTIALS=json.dumps(values))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(github_seen, seen)
            result, seen = self.load("github-repositories", role, STACK_ID=name, STACK_ROOT=stacks[name]["root"], OMIT="MIRROR_TOKEN")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(seen, {})
            self.assertNotIn(f"first-{store}", result.stderr)
            for sibling in (ORGANIZATION_STACK, "github-repositories", "other"):
                result, seen = self.load(stacks[sibling]["credential_profile"], role, STACK_ID=sibling)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse({"GITLAB_TOKEN", "MIRROR_TOKEN", "FIRST_TOKEN", "SECOND_TOKEN",
                                  "TF_VAR_first", "TF_VAR_second"} & seen.keys())

    def test_repository_supplements_reject_collisions_and_reserved_names(self):
        for destination, source in (
            ("TF_VAR_github_app_id", "FIRST_TOKEN"), ("TF_VAR_billing_email", "FIRST_TOKEN"),
            ("TF_VAR_state_passphrase", "FIRST_TOKEN"), ("TF_VAR_shared_state_passphrase", "FIRST_TOKEN"),
            ("TF_VAR_cloudflare_zone_id", "FIRST_TOKEN"), ("GH_TOKEN", "FIRST_TOKEN"),
            ("TF_VAR_first", "GITHUB_APP_ID"), ("TF_VAR_first", "CLOUDFLARE_API_TOKEN"),
        ):
            with self.subTest(destination=destination, source=source):
                config = self.github_config(**{destination: source})
                result, seen = self.load("github-repositories", "read", OPENTOFU_CLIENT_CONFIG=config)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(seen, {})

    def test_repository_supplements_do_not_reach_organization(self):
        config = self.github_config(TF_VAR_first="FIRST_TOKEN")
        result, seen = self.load("github-repositories", "read", STACK_ID=ORGANIZATION_STACK,
                                 OPENTOFU_CLIENT_CONFIG=config, TF_VAR_first="inherited", GITLAB_TOKEN="inherited")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("TF_VAR_first", seen)
        self.assertNotIn("GITLAB_TOKEN", seen)
        self.assertNotIn("FIRST_TOKEN", seen)

    def test_repository_supplements_require_selected_store(self):
        config = self.github_config(
            TF_VAR_first="FIRST_TOKEN",
            TF_VAR_second="SECOND_TOKEN",
        )
        values = {"GITHUB_APP_ID": "1", "GITHUB_APP_INSTALLATION_ID": "2",
                  "GITHUB_APP_PRIVATE_KEY_PEM": "-----BEGIN PRIVATE KEY-----Zml4dHVyZQ==-----END PRIVATE KEY-----",
                  "R2_STATE_ACCESS_KEY_ID": "key", "R2_STATE_SECRET_ACCESS_KEY": "secret",
                  "TOFU_STATE_PASSPHRASE": "passphrase", "FIRST_TOKEN": "github-first"}
        for source in ("github-environment", "onepassword-service-account"):
            result, seen = self.load("github-repositories", "read", OPENTOFU_CLIENT_CONFIG=config,
                                     CREDENTIAL_SOURCE=source, SECOND_TOKEN="inherited", OMIT="SECOND_TOKEN",
                                     OPENTOFU_CREDENTIALS=json.dumps(values))
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(seen, {})
            self.assertIn("Missing mapped provider credential", result.stderr)
            self.assertNotIn("github-first", result.stderr)
        values["SECOND_TOKEN"] = "github-second"
        result, seen = self.load("github-repositories", "write", OPENTOFU_CLIENT_CONFIG=config,
                                 CREDENTIAL_SOURCE="github-environment", OPENTOFU_CREDENTIALS=json.dumps(values))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(seen["TF_VAR_first"], "github-first")
        self.assertEqual(seen["TF_VAR_second"], "github-second")

    def test_repository_supplements_use_the_app_role(self):
        config = self.github_config(
            TF_VAR_first="FIRST_TOKEN",
            TF_VAR_second="SECOND_TOKEN",
        )
        for role, store in (("read", "plan"), ("write", "deploy")):
            result, seen = self.load("github-repositories", role, OPENTOFU_CLIENT_CONFIG=config)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(seen["TF_VAR_first"], f"first-{store}")
            self.assertEqual(seen["TF_VAR_second"], f"second-{store}")
            self.assertEqual(seen["TF_VAR_github_app_id"], f"app-{store}")

    def test_github_repository_roles_see_only_their_own_app_and_state(self):
        for role, environment, key in (("read", "plan", "cGxhbg=="), ("write", "deploy", "ZGVwbG95")):
            with self.subTest(role=role):
                result, seen = self.load("github-repositories", role)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(seen, {
                    **STATE, "TF_VAR_github_app_id": f"app-{environment}",
                    "TF_VAR_github_app_installation_id": f"installation-{environment}",
                    "TF_VAR_github_app_private_key": f"-----BEGIN PRIVATE KEY-----\n{key}\n-----END PRIVATE KEY-----",  # gitleaks:allow (a fake key)
                })

    def test_website_hosting_roles_see_their_cloudflare_token_account_zone_and_app(self):
        for role, environment, key in (("read", "plan", "cGxhbg=="), ("write", "deploy", "ZGVwbG95")):
            with self.subTest(role=role):
                result, seen = self.load("website-hosting", role)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(seen, {
                    **STATE, "CLOUDFLARE_API_TOKEN": f"cloudflare-{environment}",
                    "TF_VAR_cloudflare_account_id": "fixture-account",
                    "TF_VAR_cloudflare_zone_id": "fixture-zone",
                    "TF_VAR_github_app_id": f"app-{environment}",
                    "TF_VAR_github_app_installation_id": f"installation-{environment}",
                    "TF_VAR_github_app_private_key": f"-----BEGIN PRIVATE KEY-----\n{key}\n-----END PRIVATE KEY-----",  # gitleaks:allow (a fake key)
                })

    def test_organization_stack_also_sees_the_billing_email_from_its_github_environment(self):
        for role, environment, key in (("read", "plan", "cGxhbg=="), ("write", "deploy", "ZGVwbG95")):
            with self.subTest(role=role):
                result, seen = self.load("github-repositories", role, STACK_ID=ORGANIZATION_STACK)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(seen, {
                    **STATE, "TF_VAR_github_app_id": f"app-{environment}",
                    "TF_VAR_github_app_installation_id": f"installation-{environment}",
                    "TF_VAR_github_app_private_key": f"-----BEGIN PRIVATE KEY-----\n{key}\n-----END PRIVATE KEY-----",  # gitleaks:allow (a fake key)
                    "TF_VAR_billing_email": "billing@example.com",
                })

    def test_organization_stack_without_a_billing_email_fails_before_the_command_runs(self):
        for value in (None, ""):
            for role in ("read", "write"):
                with self.subTest(value=value, role=role):
                    result, seen = self.load("github-repositories", role, STACK_ID=ORGANIZATION_STACK,
                                             ORGANIZATION_BILLING_EMAIL=value)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(seen, {})
                    self.assertIn("ORGANIZATION_BILLING_EMAIL", result.stderr)

    def test_missing_stack_id_fails_before_the_command_runs(self):
        for profile in STACK_IDS:
            with self.subTest(profile=profile):
                result, seen = self.load(profile, "read", STACK_ID=None)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(seen, {})
                self.assertIn("STACK_ID", result.stderr)

    def test_missing_value_fails_before_the_command_runs(self):
        cases = [
            ("cloudflare-zone", name) for name in (
                "R2_STATE_ACCESS_KEY_ID", "R2_STATE_SECRET_ACCESS_KEY", "TOFU_STATE_PASSPHRASE", "CLOUDFLARE_API_TOKEN",
            )
        ] + [
            ("github-repositories", name) for name in (
                "GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_PRIVATE_KEY_PEM",
            )
        ] + [
            ("website-hosting", name) for name in (
                "R2_STATE_ACCESS_KEY_ID", "TOFU_STATE_PASSPHRASE", "CLOUDFLARE_API_TOKEN",
                "GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_PRIVATE_KEY_PEM",
            )
        ]
        for profile, name in cases:
            for role in ("read", "write"):
                with self.subTest(profile=profile, missing=name, role=role):
                    result, seen = self.load(profile, role, OMIT=name)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(seen, {})
                    self.assertIn(name, result.stderr)

    def test_missing_workflow_configuration_fails_before_the_command_runs(self):
        for profile, name in (
            ("cloudflare-zone", "R2_STATE_ENDPOINT"), ("cloudflare-zone", "R2_STATE_REGION"),
            ("cloudflare-zone", "TF_VAR_cloudflare_zone_id"), ("github-repositories", "OP_SERVICE_ACCOUNT_TOKEN"),
            ("github-repositories", "OP_ENVIRONMENT_ID"), ("github-repositories", "CREDENTIAL_PROFILE"),
            ("website-hosting", "TF_VAR_cloudflare_account_id"), ("website-hosting", "TF_VAR_cloudflare_zone_id"),
            ("website-hosting", "OP_SERVICE_ACCOUNT_TOKEN"),
        ):
            with self.subTest(missing=name):
                result, seen = self.load(profile, "read", **{name: None})
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(seen, {})
                if name.startswith("TF_VAR_"):
                    self.assertIn(name, result.stderr)

    def test_b2_rejects_ambiguous_incomplete_or_insecure_settings(self):
        settings = {"B2_STATE_ENDPOINT": "https://s3.example.com", "B2_STATE_REGION": "us-west-004",
                    "R2_STATE_ENDPOINT": None, "R2_STATE_REGION": None}
        for override, reason in (({}, "B2_STATE_ACCESS_KEY_ID"),
                                 ({"B2_STATE_REGION": None}, "B2_STATE_REGION"),
                                 ({"B2_STATE_ENDPOINT": None}, "B2_STATE_ENDPOINT"),
                                 ({"B2_STATE_ENDPOINT": "http://s3.example.com"}, "HTTPS"),
                                 ({"R2_STATE_ENDPOINT": STATE["AWS_ENDPOINT_URL_S3"]}, "only one")):
            with self.subTest(override=override):
                result, seen = self.load("cloudflare-zone", "read", **{**settings, **override})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)
                self.assertEqual(seen, {})

    def test_state_region_other_than_auto_is_rejected(self):
        for region in ("us-east-1", "AUTO", "auto "):
            with self.subTest(region=region):
                result, seen = self.load("cloudflare-zone", "read", R2_STATE_REGION=region)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(seen, {})
                self.assertIn("R2_STATE_REGION", result.stderr)

    def test_rejects_unknown_sources_roles_and_profiles(self):
        for profile, role, source in (
            ("cloudflare-zone", "read", "github"),
            ("cloudflare-zone", "read", None),
            ("github-repositories", "write", "onepassword-oidc"),
            ("cloudflare-zone", "admin", "onepassword-service-account"),
            ("cloudflare", "read", "onepassword-service-account"),
            ("unregistered-profile", "write", "onepassword-service-account"),
        ):
            with self.subTest(profile=profile, role=role, source=source):
                result, seen = self.load(profile, role, CREDENTIAL_SOURCE=source)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(seen, {})


if __name__ == "__main__":
    unittest.main()
