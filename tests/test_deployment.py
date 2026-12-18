from datetime import datetime, timedelta, timezone
import hashlib
from importlib.util import module_from_spec, spec_from_file_location
import io
import json
import os
from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import patch
import zipfile


from registry_fixture import REGISTRY, ZONE_STACK, registered_stacks
SPEC = spec_from_file_location("deployment_under_test", Path(__file__).resolve().parents[1] / ".github/ci/deployment.py")
DEPLOY = module_from_spec(SPEC)
SPEC.loader.exec_module(DEPLOY)
NOW = datetime(2026, 11, 29, 19, tzinfo=timezone.utc)
SHA = "a" * 40
REPO = "example-org/infrastructure"
STACK = ZONE_STACK
STATE_IDENTITY = REGISTRY[ZONE_STACK]["state_identity"]
WORKFLOW = ".github/workflows/opentofu-plan.yml"
PLAN = b'{"encryption_version":"v0","encrypted_data":"opaque"}'


class DeploymentTest(unittest.TestCase):
    def setUp(self):
        registered_stacks(self)
        created = (NOW - timedelta(minutes=1)).isoformat()
        self.run = {
            "id": 41, "workflow_id": 9, "path": WORKFLOW, "repository": {"full_name": REPO},
            "head_repository": {"full_name": REPO}, "head_branch": "main", "head_sha": SHA,
            "event": "workflow_dispatch", "status": "completed", "conclusion": "success",
            "run_attempt": 2, "run_started_at": created,
        }
        self.jobs = [{"name": f"stack / Plan {STACK}", "status": "completed", "conclusion": "success"}]
        self.new_artifacts = []
        self.artifact = {
            "id": 82, "name": f"{STACK}-plan-2", "expired": False, "created_at": created,
            "workflow_run": {"id": 41, "head_sha": SHA, "head_branch": "main", "repository_id": 19,
                             "head_repository_id": 19},
        }
        self.metadata = {
            "repository": REPO, "stack": STACK, "state_identity": STATE_IDENTITY, "workflow": WORKFLOW, "sha": SHA,
            "run_id": 41, "run_attempt": 2, "created_at": created,
            "plan_sha256": hashlib.sha256(PLAN).hexdigest(), "policy": "routine", "fingerprint": None,
        }

    def bundle(self, plan=PLAN, extra=None):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("plan.tfplan", plan)
            archive.writestr("provenance.json", json.dumps(self.metadata))
            if extra:
                archive.writestr(extra, "bad")
        return stream.getvalue()

    def environment(self, bundle, remote_digest=None, current=SHA):
        self.artifact["digest"] = remote_digest or "sha256:" + hashlib.sha256(bundle).hexdigest()
        responses = {
            "actions/runs/41": self.run, "actions/workflows/opentofu-plan.yml": {"id": 9, "path": WORKFLOW},
            "actions/artifacts/82": self.artifact, "branches/main": {"commit": {"sha": current}},
            "actions/runs/41/attempts/2/jobs?per_page=100": [{"jobs": self.jobs}],
            f"actions/workflows/opentofu-plan.yml/runs?branch=main&head_sha={SHA}&per_page=100": [
                {"workflow_runs": [self.run]},
            ],
            "actions/runs/41/artifacts?per_page=100": [{"artifacts": [self.artifact, *self.new_artifacts]}],
            "collaborators/operator/permission": {"permission": "write", "user": {"type": "User", "id": 5}},
            "collaborators/rerunner/permission": {"permission": "maintain", "user": {"type": "User", "id": 6}},
        }

        def api(endpoint, *_):
            return responses[endpoint.removeprefix(f"repos/{REPO}/")]

        return patch.dict(os.environ, {
            "GITHUB_REPOSITORY": REPO, "GITHUB_REPOSITORY_ID": "19", "GITHUB_REF": "refs/heads/main",
            "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_ACTOR": "operator", "GITHUB_ACTOR_ID": "5",
            "GITHUB_TRIGGERING_ACTOR": "rerunner", "GITHUB_SHA": SHA, "STACK_ID": STACK,
            "STATE_IDENTITY": STATE_IDENTITY, "PLAN_RUN_ID": "41", "PLAN_ARTIFACT_ID": "82",
        }), patch.object(DEPLOY, "api", api), patch.object(DEPLOY, "download", return_value=bundle)

    def check_bundle(self, folder, bundle, remote_digest=None, current=SHA):
        env, api, downloaded = self.environment(bundle, remote_digest, current)
        with env, api, downloaded:
            DEPLOY.fetch(folder, NOW)

    def test_extracts_only_the_exact_verified_encrypted_plan(self):
        with tempfile.TemporaryDirectory() as temp:
            self.check_bundle(temp, self.bundle())
            self.assertEqual((Path(temp) / "plan.tfplan").read_bytes(), PLAN)

    def test_rejects_identity_freshness_and_tampering_before_extracting(self):
        old = (NOW - timedelta(hours=1)).isoformat()
        for field, value in (("event", "pull_request"), ("workflow_id", 3),
                             ("head_branch", "other"), ("run_started_at", old)):
            with self.subTest(field=field), patch.dict(self.run, {field: value}), tempfile.TemporaryDirectory() as temp:
                with self.assertRaises(DEPLOY.DeploymentError):
                    self.check_bundle(temp, self.bundle())
                self.assertEqual(list(Path(temp).iterdir()), [])
        for field, value in (("id", 44), ("created_at", old), ("expired", True), ("workflow_run", {"id": 40})):
            with self.subTest(field=field), patch.dict(self.artifact, {field: value}), tempfile.TemporaryDirectory() as temp:
                with self.assertRaises(DEPLOY.DeploymentError):
                    self.check_bundle(temp, self.bundle())
                self.assertEqual(list(Path(temp).iterdir()), [])
        for field, value in (("stack", "wrong-stack"), ("state_identity", "wrong-state"), ("sha", "b" * 40), ("created_at", old), ("policy", "blocked"), ("policy", "no-changes"), ("run_attempt", 3)):
            with self.subTest(field=field), patch.dict(self.metadata, {field: value}), tempfile.TemporaryDirectory() as temp:
                with self.assertRaises(DEPLOY.DeploymentError):
                    self.check_bundle(temp, self.bundle())
                self.assertEqual(list(Path(temp).iterdir()), [])
        for bundle, digest, current in (
            (self.bundle(), "sha256:" + "b" * 64, SHA),
            (self.bundle(plan=b"tampered"), None, SHA),
            (self.bundle(extra="../unexpected"), None, SHA),
            (self.bundle(), None, "b" * 40),
        ):
            with self.subTest(bundle_size=len(bundle), digest=digest, current=current), tempfile.TemporaryDirectory() as temp:
                with self.assertRaises(DEPLOY.DeploymentError):
                    self.check_bundle(temp, bundle, digest, current)
                self.assertEqual(list(Path(temp).iterdir()), [])

    def test_superseding_zero_change_artifact_and_failed_stack_block_apply(self):
        self.new_artifacts.append({
            "id": 83, "name": "unrelated-stack-plan-2", "created_at": NOW.isoformat(),
        })
        with tempfile.TemporaryDirectory() as temp:
            self.check_bundle(temp, self.bundle())
            self.new_artifacts.append({
                "id": 84, "name": f"{STACK}-plan-3", "created_at": NOW.isoformat(),
            })
            with self.assertRaisesRegex(DEPLOY.DeploymentError, "supersedes"):
                self.check_bundle(temp, self.bundle())
            self.new_artifacts.clear()
            self.jobs[0]["conclusion"] = "failure"
            with self.assertRaisesRegex(DEPLOY.DeploymentError, "planning successfully"):
                self.check_bundle(temp, self.bundle())

    def test_successful_stack_is_usable_while_sibling_is_failed_and_run_is_in_progress(self):
        self.run.update(status="in_progress", conclusion=None)
        self.jobs.append({"name": "stack / Plan other-stack", "status": "completed", "conclusion": "failure"})
        with tempfile.TemporaryDirectory() as temp:
            self.check_bundle(temp, self.bundle())

    def test_ready_rechecks_current_main_freshness_and_saved_bytes(self):
        with tempfile.TemporaryDirectory() as temp:
            env, api, downloaded = self.environment(self.bundle())
            with env, api, downloaded, patch.object(DEPLOY, "datetime") as clock:
                clock.fromisoformat.side_effect = datetime.fromisoformat
                clock.now.return_value = NOW
                DEPLOY.fetch(temp, NOW)
                with self.assertRaisesRegex(DEPLOY.DeploymentError, "plan-only"):
                    DEPLOY.ready(temp)
                config = Path(temp, "client.json")
                with patch.dict(os.environ, {"OPENTOFU_CLIENT_CONFIG": str(config)}):
                    config.write_text(json.dumps({"deployment": {"default": "automatic", "stacks": {STACK: "manual"}}}))
                    with self.assertRaisesRegex(DEPLOY.DeploymentError, "no comparable fingerprint"):
                        DEPLOY.ready(temp)
                    with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "push"}), self.assertRaisesRegex(
                        DEPLOY.DeploymentError, "manual"
                    ):
                        DEPLOY.check_mode()
                clock.now.return_value = NOW + timedelta(hours=1)
                with self.assertRaises(DEPLOY.DeploymentError):
                    DEPLOY.ready(temp)
                clock.now.return_value = NOW
                (Path(temp) / "plan.tfplan").write_bytes(b"modified")
                with self.assertRaises(DEPLOY.DeploymentError):
                    DEPLOY.ready(temp)

    def test_push_only_rejects_dispatch_even_with_delete_confirmation(self):
        config = Path(os.environ["OPENTOFU_CLIENT_ROOT"]) / "client.json"
        config.write_text(json.dumps({"deployment": {"default": "automatic", "stacks": {STACK: "push-only"}}}))
        for policy in ("routine", "delete"):
            for attempt in ("1", "2"):
                with self.subTest(policy=policy, attempt=attempt), patch.dict(
                    os.environ, OPENTOFU_CLIENT_CONFIG=str(config), STACK_ID=STACK,
                    GITHUB_EVENT_NAME="workflow_dispatch", ALLOW_DELETE="true", GITHUB_RUN_ATTEMPT=attempt,
                ), self.assertRaisesRegex(DEPLOY.DeploymentError, "push-only"):
                    DEPLOY.check_policy(policy)

    def test_manual_delete_requires_explicit_opt_in_for_this_dispatch(self):
        self.metadata["policy"] = "delete"
        for attempt, allowed, accepted in (("1", "false", False), ("1", "true", True), ("2", "true", False)):
            with self.subTest(attempt=attempt, allowed=allowed), tempfile.TemporaryDirectory() as temp, \
                 patch.dict(os.environ, {"GITHUB_RUN_ATTEMPT": attempt, "ALLOW_DELETE": allowed}):
                if accepted:
                    self.check_bundle(temp, self.bundle())
                    self.assertEqual((Path(temp) / "plan.tfplan").read_bytes(), PLAN)
                else:
                    with self.assertRaisesRegex(DEPLOY.DeploymentError, "explicitly confirm"):
                        self.check_bundle(temp, self.bundle())
                    self.assertEqual(list(Path(temp).iterdir()), [])

    def test_automatic_apply_rechecks_merge_approval_and_holds_an_uncomparable_plan(self):
        self.run["event"] = "push"
        with tempfile.TemporaryDirectory() as temp:
            env, api, downloaded = self.environment(self.bundle())
            with env, api, downloaded, patch.dict(os.environ, {"GITHUB_EVENT_NAME": "push", "GITHUB_RUN_ID": "41",
                                                               "GITHUB_RUN_ATTEMPT": "2"}), \
                 patch.object(DEPLOY, "datetime") as clock:
                clock.fromisoformat.side_effect = datetime.fromisoformat
                clock.now.return_value = NOW
                config = Path(temp, "client.json")
                config.write_text(json.dumps({"deployment": {"default": "push-only"}}))
                os.environ["OPENTOFU_CLIENT_CONFIG"] = str(config)
                DEPLOY.fetch(temp, NOW)
                with self.assertRaisesRegex(DEPLOY.DeploymentError, "no comparable fingerprint"):
                    DEPLOY.ready(temp)


class DeploymentGateTest(unittest.TestCase):
    def test_all_registered_results_required_before_selecting_automatic_stacks(self):
        registered_stacks(self)
        root = Path(os.environ["OPENTOFU_CLIENT_ROOT"])
        config = root / "client.json"
        other = "github-repositories"
        results = root / "results"
        results.mkdir()
        (results / f"{STACK}.json").write_text('["routine","true","82"]')
        with patch.dict(os.environ, OPENTOFU_CLIENT_CONFIG=str(config), GITHUB_OUTPUT=str(root / "out")):
            config.write_text(json.dumps({"deployment": {"default": "automatic", "stacks": {"typo": "manual"}}}))
            with self.assertRaisesRegex(DEPLOY.DeploymentError, "typo"):
                DEPLOY.gate(results)
            for default in ("manual", "plan-only"):
                with self.subTest(default=default), self.assertRaisesRegex(DEPLOY.DeploymentError, "restrict"):
                    config.write_text(json.dumps({"deployment": {"default": default, "stacks": {STACK: "push-only"}}}))
                    DEPLOY.gate(results)
            config.write_text(json.dumps({"deployment": {"default": "automatic", "stacks": {STACK: "push-only", other: "plan-only"}}}))
            for invalid in (None, '["no-changes","false","83"]', '["routine","false","83"]', '["blocked","","83"]', '["routine","true",""]'):
                if invalid:
                    (results / f"{other}.json").write_text(invalid)
                with self.assertRaisesRegex(DEPLOY.DeploymentError, other):
                    DEPLOY.gate(results)
                self.assertFalse((root / "out").exists())
            for policy in ("routine", "no-changes"):
                if policy == "no-changes":
                    config.write_text(json.dumps({"deployment": {"default": "automatic"}}))
                (results / f"{other}.json").write_text(json.dumps([policy, "true", "83"]))
                DEPLOY.gate(results)
                outputs = dict(line.split("=", 1) for line in (root / "out").read_text().splitlines())
                self.assertEqual([(item["id"], item["artifact_id"]) for item in json.loads(outputs["matrix"])["include"]],
                                 [(STACK, "82")])
