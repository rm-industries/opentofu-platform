"""scripts/local-plan.sh, run against a copy of the sample client with a fake `op` and `tofu`."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

from test_website_hosting_plan import ACCOUNT, ACCOUNT_SECRET, ZONE, creation_plan


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/local-plan.sh"
FAKES = Path(__file__).resolve().parent / "fakes"
STACK = "example-website"
STACK_ROOT = "stacks/website/example.com"
ENVIRONMENT = "fixture-plan-environment"
CLIENT_REPOSITORY = "example-org/example-client"
# The client's tofu-plan GitHub environment variables, as `gh api` lists them.
PLAN_VARIABLES = {
    "R2_STATE_ENDPOINT": "https://github-variable.r2.cloudflarestorage.com",
    "CLOUDFLARE_ACCOUNT_ID": ACCOUNT, "CLOUDFLARE_ZONE_ID": "0" * 32,
    "ORGANIZATION_BILLING_EMAIL": "billing@example.com",
}
EXPORTED = ("R2_STATE_ENDPOINT", "TF_VAR_cloudflare_account_id", "TF_VAR_cloudflare_zone_id",
            "ORGANIZATION_BILLING_EMAIL")
# Every value the fake 1Password Environment loads. None may ever be printed.
SECRETS = ("fixture-state-key", "fixture-state-secret", "fixture-state-passphrase", "fixture-cloudflare-token",
           "Zml4dHVyZQ==", ACCOUNT_SECRET)


class LocalPlanHarness(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name).resolve()
        self.client = self.folder / "client"
        shutil.copytree(ROOT / "examples/client", self.client)
        (self.folder / "plans.json").write_text(json.dumps({STACK_ROOT: creation_plan()}))
        self.temp = self.folder / "tmp"
        self.temp.mkdir()

    def environment(self, **overrides):
        env = {
            "PATH": f"{FAKES}{os.pathsep}{os.environ['PATH']}", "HOME": str(self.folder), "LANG": "C.UTF-8",
            "TMPDIR": str(self.temp), "OPENTOFU_CLIENT_ROOT": str(self.client),
            "FAKE_LOGS": str(self.folder), "FAKE_TOFU_PLANS": str(self.folder / "plans.json"),
            # The signed-in desktop app, not a service-account token, authorizes a local `op`.
            "FAKE_OP_SESSION": "unlocked",
            # The plan GitHub environment's variables, which the operator exports.
            "R2_STATE_ENDPOINT": "https://fixture-account.r2.cloudflarestorage.com",
            "TF_VAR_cloudflare_account_id": ACCOUNT, "TF_VAR_cloudflare_zone_id": ZONE,
            "ORGANIZATION_BILLING_EMAIL": "billing@example.com",
            **overrides,
        }
        return {name: value for name, value in env.items() if value is not None}

    def run_plan(self, *args, **overrides):
        env = self.environment(**overrides)
        started = time.monotonic()
        result = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)
        result.elapsed = time.monotonic() - started
        return result

    def log(self, name):
        path = self.folder / f"{name}.log"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def github_environment(self, variables=PLAN_VARIABLES, environment="tofu-plan"):
        responses = self.folder / "gh.json"
        responses.write_text(json.dumps({
            f"repos/{CLIENT_REPOSITORY}/environments/{environment}/variables?per_page=30": [{
                "total_count": len(variables),
                "variables": [{"name": name, "value": value} for name, value in variables.items()],
            }],
        }))
        return {"FAKE_GH_REPOSITORY": CLIENT_REPOSITORY, "FAKE_GH_RESPONSES": str(responses)}

    def plans(self):
        return [entry for entry in self.log("tofu") if entry["command"] == "plan"]


class LocalPlanTest(LocalPlanHarness):
    def test_environment_values_stay_out_of_local_output(self):
        from test_website_hosting_plan import resource

        plan = creation_plan()
        unchanged = {"env_vars": {"STATIC": {"value": "static-marker"}}}
        plan["resource_changes"].extend([
            resource("example_copy.main", ["update"], {"copy": "old-marker"},
                     {"copy": "new-marker", "other": "static-marker"}),
            resource("render_web_service.static", ["no-op"], unchanged, unchanged),
        ])
        plan["resource_changes"].append(resource(
            "render_web_service.example", ["update"],
            {"env_vars": {"SETTING": {"value": "old-marker"}}},
            {"env_vars": {"SETTING": {"value": "new-marker"}}},
        ))
        (self.folder / "plans.json").write_text(json.dumps({STACK_ROOT: plan}))
        result = self.run_plan(STACK, ENVIRONMENT)
        self.assertIn("SETTING", result.stdout)
        self.assertNotIn("marker", result.stdout + result.stderr)

    def test_a_signed_in_plan_prints_only_the_sanitized_result(self):
        result = self.run_plan(STACK, ENVIRONMENT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"### OpenTofu local plan for `{STACK}`", result.stdout)
        self.assertIn("**Create** <code>&quot;cloudflare&#95;ruleset.redirects&quot;</code>", result.stdout)
        for secret in SECRETS:
            self.assertNotIn(secret, result.stdout + result.stderr)
        self.assertEqual([entry["environment"] for entry in self.log("op")], [ENVIRONMENT])
        planned = {Path(entry["stack"]) for entry in self.log("tofu")}
        self.assertEqual(planned, {self.client / STACK_ROOT})
        # The private plan, its JSON and the OpenTofu log are removed.
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_a_locked_1password_that_never_answers_times_out_with_a_clear_message(self):
        result = self.run_plan(STACK, ENVIRONMENT, FAKE_OP_SESSION="locked", LOCAL_PLAN_OP_TIMEOUT="2")
        self.assertNotEqual(result.returncode, 0)
        self.assertLess(result.elapsed, 15)
        self.assertIn("1Password is locked or not signed in", result.stderr)
        self.assertEqual((result.stdout, self.log("tofu")), ("", []))
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_a_signed_out_1password_fails_at_once_with_the_same_message(self):
        result = self.run_plan(STACK, ENVIRONMENT, FAKE_OP_SESSION="signed-out")
        self.assertNotEqual(result.returncode, 0)
        self.assertLess(result.elapsed, 15)
        self.assertIn("1Password is locked or not signed in", result.stderr)
        self.assertEqual(self.log("tofu"), [])

    def test_a_missing_environment_id_fails_before_calling_1password(self):
        result = self.run_plan(STACK)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Missing the plan 1Password Environment ID", result.stderr)
        self.assertIn("OP_ENVIRONMENT_ID", result.stderr)
        self.assertEqual(self.log("op"), [])

    def test_the_environment_id_can_come_from_op_environment_id(self):
        result = self.run_plan(STACK, OP_ENVIRONMENT_ID=ENVIRONMENT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([entry["environment"] for entry in self.log("op")], [ENVIRONMENT])

    def test_an_unregistered_stack_fails_before_calling_1password(self):
        result = self.run_plan("not-a-stack", ENVIRONMENT)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unknown OpenTofu stack.", result.stderr)
        self.assertEqual(self.log("op"), [])

    def test_a_failed_plan_prints_no_secret_and_cleans_up(self):
        (self.folder / "plans.json").write_text("{}")
        result = self.run_plan(STACK, ENVIRONMENT)
        self.assertNotEqual(result.returncode, 0)
        for secret in SECRETS:
            self.assertNotIn(secret, result.stdout + result.stderr)
        self.assertEqual(list(self.temp.iterdir()), [])


class PlanVariablesTest(LocalPlanHarness):
    """The plan GitHub environment's non-secret variables come from the operator's shell or, failing that, from the
    client repository's `tofu-plan` environment through gh."""

    def test_repository_plan_loads_both_supplements_with_app(self):
        registry = self.client / "opentofu-stacks.json"
        stacks = json.loads(registry.read_text())
        stacks["example-repositories"] = stacks.pop("github-repositories")
        registry.write_text(json.dumps(stacks))
        config = self.client / "opentofu-client.json"
        config.write_text(json.dumps({**json.loads(config.read_text()),
            "github_repository_stack": "example-repositories", "github_repository_variables": {
            "TF_VAR_first": "FIRST_TOKEN", "TF_VAR_second": "SECOND_TOKEN",
            "GITLAB_TOKEN": "MIRROR_TOKEN",
        }}))
        (self.folder / "plans.json").write_text(json.dumps({"stacks/github/repositories": {
            "format_version": "1.2", "complete": True, "errored": False,
            "resource_changes": [], "output_changes": {}, "_check_repository_inputs": True,
        }}))
        values = {"FIRST_TOKEN": "first-plan", "SECOND_TOKEN": "second-plan", "MIRROR_TOKEN": "mirror-plan"}
        result = self.run_plan("example-repositories", ENVIRONMENT, FAKE_OP_EXTRA=json.dumps(values))
        self.assertEqual(len(self.plans()), 1)
        self.assertEqual(result.returncode, 0, result.stderr)
        for secret in values.values():
            self.assertNotIn(secret, result.stdout + result.stderr)
        self.assertEqual(list(self.temp.iterdir()), [])

    def custom_profile(self, **settings):
        config = self.client / "opentofu-client.json"
        data = json.loads(config.read_text())
        data["credential_profiles"] = {"example": {
            "plan_environment": "example-plan", "apply_environment": "example-apply",
            "inputs": ["TF_VAR_cloudflare_zone_id"],
            "variables": {"EXAMPLE_TOKEN": "SERVICE_TOKEN"}, **settings,
        }}
        config.write_text(json.dumps(data))
        registry = self.client / "opentofu-stacks.json"
        stacks = json.loads(registry.read_text())
        stacks[STACK]["credential_profile"] = "example"
        registry.write_text(json.dumps(stacks))

    def test_default_profile_rejects_registry_rebinding(self):
        self.custom_profile(allowed_stacks={
            STACK: {"root": STACK_ROOT, "state_identity": "website-hosting-example-com"},
        })
        config = self.client / "opentofu-client.json"
        data = json.loads(config.read_text())
        data["stack_defaults"] = {"credential_profile": "example"}
        config.write_text(json.dumps(data))
        registry = self.client / "opentofu-stacks.json"
        entry = {"root": STACK_ROOT, "state_identity": "website-hosting-example-com"}
        (self.client / "stacks/other").mkdir()
        for name, change in (("other", {}), (STACK, {"root": "stacks/other"}),
                             (STACK, {"state_identity": "other"})):
            registry.write_text(json.dumps({name: {**entry, **change}}))
            result = self.run_plan(name, ENVIRONMENT)
            self.assertIn("Invalid OpenTofu stack registry", result.stderr)

    def test_custom_plan_environment_and_mapping(self):
        self.custom_profile(state_passphrase_alias="TF_VAR_state_passphrase", allowed_stacks={
            STACK: {"root": STACK_ROOT, "state_identity": "website-hosting-example-com"},
        })
        for variables in ({"R2_STATE_ENDPOINT": "https://r2.example.com"},
                          {"B2_STATE_ENDPOINT": "https://b2.example.com", "B2_STATE_REGION": "us-west-004"}):
            with self.subTest(variables=variables):
                result = self.run_plan(
                    STACK, ENVIRONMENT, **dict.fromkeys(EXPORTED),
                    **self.github_environment({**variables, "CLOUDFLARE_ZONE_ID": ZONE}, "example-plan"),
                    FAKE_OP_EXTRA=json.dumps({"SERVICE_TOKEN": "fixture-plan-token", "DEPLOY_TOKEN": "private"}))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(self.plans()[-1]["state_alias"])
                self.assertEqual(self.plans()[-1]["zone_id"], ZONE)
                self.assertEqual(self.plans()[-1]["state_endpoint"], next(iter(variables.values())))
                self.assertIn("**Create**", result.stdout)
                for secret in (*SECRETS, "fixture-plan-token"):
                    self.assertNotIn(secret, result.stdout + result.stderr)
                self.assertEqual(list(self.temp.iterdir()), [])

    def test_custom_mapping_cannot_fall_back_to_shell_credentials(self):
        self.custom_profile()
        result = self.run_plan(STACK, ENVIRONMENT, SERVICE_TOKEN="inherited")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Missing mapped provider credential", result.stderr)
        self.assertNotIn("locked", result.stderr)
        self.assertEqual(self.plans(), [])
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_b2_plan_uses_the_configured_region_and_endpoint(self):
        variables = dict(PLAN_VARIABLES)
        del variables["R2_STATE_ENDPOINT"]
        variables.update(B2_STATE_ENDPOINT="https://s3.example.com", B2_STATE_REGION="us-west-004")
        result = self.run_plan(STACK, ENVIRONMENT, **self.github_environment(variables), **dict.fromkeys(EXPORTED))
        self.assertEqual(result.returncode, 0, result.stderr)
        [plan] = self.plans()
        self.assertEqual((plan["state_endpoint"], plan["state_region"]), ("https://s3.example.com", "us-west-004"))

    def test_unexported_variables_are_read_from_the_client_repositorys_tofu_plan_environment(self):
        result = self.run_plan(STACK, ENVIRONMENT, **self.github_environment(), **dict.fromkeys(EXPORTED))
        self.assertEqual(result.returncode, 0, result.stderr)
        [plan] = self.plans()
        self.assertEqual((plan["state_endpoint"], plan["zone_id"]),
                         (PLAN_VARIABLES["R2_STATE_ENDPOINT"], PLAN_VARIABLES["CLOUDFLARE_ZONE_ID"]))

    def test_exported_variables_win_over_the_github_environment(self):
        result = self.run_plan(STACK, ENVIRONMENT, **self.github_environment())
        self.assertEqual(result.returncode, 0, result.stderr)
        [plan] = self.plans()
        self.assertEqual((plan["state_endpoint"], plan["zone_id"]),
                         ("https://fixture-account.r2.cloudflarestorage.com", ZONE))

    def test_an_unreadable_github_environment_fails_clearly_before_calling_1password(self):
        result = self.run_plan(STACK, ENVIRONMENT, **dict.fromkeys(EXPORTED))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Could not read the tofu-plan GitHub environment's variables", result.stderr)
        self.assertIn("R2_STATE_ENDPOINT", result.stderr)
        self.assertEqual(self.log("op"), [])


class HostileEnvironmentTest(LocalPlanHarness):
    """The 1Password Environment's values reach the inner stages, so none of them may change what runs."""

    def test_bash_env_and_shellopts_from_the_environment_neither_run_code_nor_trace_secrets(self):
        hook = self.folder / "hook.sh"
        hook.write_text(f"touch {self.folder / 'hook-ran'}\n")
        result = self.run_plan(STACK, ENVIRONMENT, FAKE_OP_EXTRA=json.dumps({
            "BASH_ENV": str(hook), "SHELLOPTS": "xtrace",
        }))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.folder / "hook-ran").exists())
        for secret in SECRETS:
            self.assertNotIn(secret, result.stdout + result.stderr)

    def test_the_environment_cannot_redirect_the_stack_profile_or_ready_file(self):
        decoy = self.folder / "decoy-ready"
        result = self.run_plan(STACK, ENVIRONMENT, FAKE_OP_EXTRA=json.dumps({
            "STACK_ID": "github-organization", "STACK_ROOT": "stacks/github/organization",
            "CREDENTIAL_PROFILE": "github-repositories", "LOCAL_PLAN_READY": str(decoy),
        }))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({Path(plan["stack"]) for plan in self.plans()}, {self.client / STACK_ROOT})
        self.assertIn(f"### OpenTofu local plan for `{STACK}`", result.stdout)
        self.assertFalse(decoy.exists())


class InternalStageTest(LocalPlanHarness):
    def test_the_internal_stages_refuse_to_run_without_the_outer_stages_marker(self):
        private = self.folder / "private"
        private.mkdir()
        for stage in ("--loaded", "--plan"):
            with self.subTest(stage=stage):
                result = self.run_plan(stage, str(private), STACK, STACK_ROOT, "website-hosting",
                                       LOCAL_PLAN_STAGE="forged")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("internal stage", result.stderr)
                self.assertEqual(self.log("tofu"), [])


class StoppingTest(LocalPlanHarness):
    """A hung 1Password is stopped for certain, and an interrupted run cleans up after its children."""

    def op_pid(self):
        path = self.folder / "op.pid"
        deadline = time.monotonic() + 20
        while not (path.exists() and path.read_text().strip()):
            self.assertLess(time.monotonic(), deadline, "op never started")
            time.sleep(0.1)
        return int(path.read_text())

    def assert_stopped(self, pid):
        deadline = time.monotonic() + 5
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            self.assertLess(time.monotonic(), deadline, "op is still running")
            time.sleep(0.1)

    def test_a_1password_that_ignores_sigterm_is_killed_after_the_grace_period(self):
        result = self.run_plan(STACK, ENVIRONMENT, FAKE_OP_SESSION="stubborn", LOCAL_PLAN_OP_TIMEOUT="1",
                               LOCAL_PLAN_KILL_GRACE="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertLess(result.elapsed, 15)
        self.assertIn("1Password is locked or not signed in", result.stderr)
        self.assert_stopped(self.op_pid())
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_sigterm_and_sigint_stop_the_run_with_their_exit_status_and_clean_up(self):
        for sent, status in ((signal.SIGTERM, 143), (signal.SIGINT, 130)):
            with self.subTest(signal=sent):
                (self.folder / "op.pid").unlink(missing_ok=True)
                process = subprocess.Popen(
                    ["bash", str(SCRIPT), STACK, ENVIRONMENT], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env=self.environment(FAKE_OP_SESSION="stubborn", LOCAL_PLAN_OP_TIMEOUT="60",
                                         LOCAL_PLAN_KILL_GRACE="1"),
                )
                self.addCleanup(process.kill)
                pid = self.op_pid()
                process.send_signal(sent)
                process.communicate(timeout=20)
                self.assertEqual(process.returncode, status)
                self.assert_stopped(pid)
                self.assertEqual(list(self.temp.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
