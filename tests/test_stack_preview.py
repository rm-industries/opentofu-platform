import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from registry_fixture import REGISTRY, REPOSITORIES_STACK, ZONE_STACK, repository_copy


REPO = "example-org/infrastructure"
BASE, HEAD, MERGE, TREE = (character * 40 for character in "abcd")
USER = {"type": "User", "login": "maintainer", "id": 123}
BOT = {"type": "Bot", "login": "github-actions[bot]", "id": 41898282}
PULL = {
    "number": 12, "state": "open", "mergeable": True, "merge_commit_sha": MERGE, "user": USER, "changed_files": 0,
    "head": {"sha": HEAD, "repo": {"id": 321}}, "base": {"ref": "main", "repo": {"id": 321}},
}


class PreviewHarness(unittest.TestCase):
    registry = REGISTRY
    # The registry in the PR's test merge. None means the PR leaves main's registry unchanged.
    proposed = None

    def setUp(self):
        self.script = repository_copy(self, self.registry) / ".github/ci/preview.py"
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        gh = self.folder / "gh"
        gh.write_text("#!" + sys.executable + """
import base64, json, os, sys
from pathlib import Path
endpoint = sys.argv[2]
if '--method' in sys.argv:
    Path('request').write_text(json.dumps(sys.argv[2:]))
    print('{}')
elif endpoint.endswith('/comments'):
    print(Path('comments').read_text())
elif endpoint.endswith('/files?per_page=100'):
    print(os.environ['TEST_FILES'])
elif '/contents/opentofu-stacks.json?ref=' in endpoint:
    ref = endpoint.rsplit('=', 1)[1]
    registry = os.environ['TEST_PR_REGISTRY'] if ref == os.environ['PREVIEW_MERGE'] else os.environ['TEST_HEAD_REGISTRY']
    if registry == 'missing':
        sys.exit(1)
    print(json.dumps({'encoding': 'base64', 'content': base64.b64encode(registry.encode()).decode()}))
elif '/contents/' in endpoint:
    path, ref = endpoint.split('/contents/', 1)[1].split('?ref=')
    contents = json.loads(os.environ.get('TEST_CONTENTS', '{}'))
    if f'{path}@{ref}' not in contents:
        sys.exit(1)
    text = contents[f'{path}@{ref}']
    print(json.dumps({'encoding': 'base64', 'content': base64.b64encode(text.encode()).decode()}))
elif endpoint.endswith('/permission'):
    print(os.environ['TEST_PERMISSION'])
elif endpoint.endswith('/git/ref/heads/main'):
    print(os.environ['TEST_BASE'])
elif endpoint.endswith('/artifacts?per_page=100'):
    print(os.environ['TEST_ARTIFACTS'])
elif '/actions/runs/' in endpoint:
    print('{"run_attempt":1,"conclusion":"success"}')
elif '/git/commits/' in endpoint:
    merges = json.loads(os.environ.get('TEST_MERGES', '{}'))
    print(json.dumps(merges[endpoint.rsplit('/', 1)[1]]) if merges else os.environ['TEST_MERGE'])
elif 'TEST_PULLS' in os.environ:
    # A sequence of PR reads, as GitHub rebuilds the test merge. The last one repeats.
    reads = Path('pull-reads')
    count = int(reads.read_text()) if reads.exists() else 0
    reads.write_text(str(count + 1))
    pulls = json.loads(os.environ['TEST_PULLS'])
    print(json.dumps(pulls[min(count, len(pulls) - 1)]))
else:
    print(os.environ['TEST_PULL'])
""")
        gh.chmod(0o700)
        (self.folder / "event").write_text(json.dumps({"pull_request": PULL, "sender": USER}))
        (self.folder / "comments").write_text("[[]]")

    def run_script(self, *args, artifact_expires=None, **overrides):
        expires = artifact_expires or datetime.now(timezone.utc) + timedelta(hours=2)
        artifacts = [{
            "name": f"preview-12-1-{stack}", "expired": False, "expires_at": expires.isoformat(),
        } for stack in {**(self.proposed or {}), **self.registry}]
        return subprocess.run(
            [sys.executable, self.script, *args], cwd=self.folder, capture_output=True, text=True,
            env={
                **os.environ,
                "PATH": f"{self.folder}{os.pathsep}{os.environ['PATH']}",
                "GITHUB_EVENT_PATH": "event",
                "GITHUB_EVENT_NAME": "pull_request_target",
                "GITHUB_OUTPUT": "output",
                "GITHUB_REPOSITORY": REPO,
                "GITHUB_REPOSITORY_ID": "321",
                "GITHUB_SERVER_URL": "https://github.com",
                "GITHUB_REF": "refs/heads/main",
                "GITHUB_SHA": BASE,
                "GITHUB_RUN_ID": "25",
                "GITHUB_RUN_ATTEMPT": "1",
                "PR_NUMBER": "12",
                "PREVIEW_HEAD": HEAD,
                "PREVIEW_BASE": BASE,
                "PREVIEW_MERGE": MERGE,
                "TEST_ARTIFACTS": json.dumps([{"artifacts": artifacts}]),
                "TEST_PULL": json.dumps(PULL),
                "TEST_FILES": json.dumps([[]]),
                "TEST_BASE": json.dumps({"object": {"sha": BASE}}),
                "TEST_PERMISSION": json.dumps({"permission": "write", "user": USER}),
                "TEST_PR_REGISTRY": json.dumps(self.registry if self.proposed is None else self.proposed),
                "TEST_HEAD_REGISTRY": json.dumps({}),
                "TEST_MERGE": json.dumps({"parents": [{"sha": BASE}, {"sha": HEAD}], "tree": {"sha": TREE}}),
                **overrides,
            },
        )

    def outputs(self):
        return dict(line.split("=", 1) for line in (self.folder / "output").read_text().splitlines())

    def matrix(self):
        return {entry["id"]: entry for entry in json.loads(self.outputs()["matrix"])["include"]}

    def published_body(self):
        return json.loads((self.folder / "request").read_text())[-1][len("body="):]

    def write_artifact(self, result, name=f"preview-12-1-{ZONE_STACK}"):
        artifact = self.folder / "artifacts" / name if name else self.folder / "artifacts"
        artifact.mkdir(parents=True, exist_ok=True)
        (artifact / "preview.json").write_text(json.dumps(result))


class StackPreviewTests(PreviewHarness):
    def test_large_stack_can_use_unused_comment_space(self):
        summary = "é" * 15000
        for stack_id in self.registry:
            changed = stack_id == REPOSITORIES_STACK
            self.write_artifact({
                "tree": TREE, "status": "changes" if changed else "no-changes",
                "fingerprint": "e" * 64, "summary": summary if changed else "No changes.",
            }, f"preview-12-1-{stack_id}")
        published = self.run_script("publish", "artifacts")
        self.assertEqual(published.returncode, 0, published.stderr)
        body = self.published_body()
        self.assertTrue(summary in body)
        self.assertIn("Preview ID `", body)

    def test_combined_overflow_withholds_comparison_for_omitted_summaries(self):
        for stack_id in self.registry:
            self.write_artifact({
                "tree": TREE, "status": "changes", "fingerprint": "e" * 64, "summary": "é" * 15000,
            }, f"preview-12-1-{stack_id}")
        published = self.run_script("publish", "artifacts")
        self.assertEqual(published.returncode, 0, published.stderr)
        body = self.published_body()
        self.assertLessEqual(len(body.encode()), 60000)
        self.assertIn("Automatic comparison is unavailable", body)
        self.assertNotIn("e" * 64, body)


    def test_credentialed_matrix_requires_the_live_same_repo_revision_and_writer(self):
        output = self.folder / "output"
        for overrides in (
            {"TEST_PERMISSION": json.dumps({"permission": "read", "user": USER})},
            {"TEST_BASE": json.dumps({"object": {"sha": "e" * 40}})},
            {"TEST_PULL": json.dumps({**PULL, "head": {**PULL["head"], "sha": "e" * 40}})},
            {"TEST_PULL": json.dumps({**PULL, "head": {**PULL["head"], "repo": {"id": 999}}})},
        ):
            with self.subTest(overrides=overrides):
                checked = self.run_script("select", **overrides)
                self.assertEqual(checked.returncode, 0, checked.stderr)
                self.assertFalse(output.exists())
        checked = self.run_script("select")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(output.read_text().splitlines()[:3], [f"head={HEAD}", f"base={BASE}", f"merge={MERGE}"])

    def test_bot_updates_one_comment_deduplicates_and_expires_it_on_main_advance(self):
        request = self.folder / "request"
        for stack_id in self.registry:
            self.write_artifact({
                "tree": TREE, "status": "no-changes", "fingerprint": "e" * 64,
                "summary": f"No changes for {stack_id}.",
            }, f"preview-12-1-{stack_id}")
        comments = self.folder / "comments"
        comments.write_text(json.dumps([[{
            "body": "<!-- opentofu-preview -->\nOld preview", "id": 8, "user": BOT,
        }]]))
        published = self.run_script("publish", "artifacts")
        self.assertEqual(published.returncode, 0, published.stderr)
        endpoint, _, method, _, body = json.loads(request.read_text())
        self.assertEqual((endpoint, method), (f"repos/{REPO}/issues/comments/8", "PATCH"))
        body = body[len("body="):]
        self.assertIn(f"Head `{HEAD}` · Base `{BASE}`", body)
        for stack_id in self.registry:
            self.assertIn(f"No changes for {stack_id}.", body)
        comments.write_text(json.dumps([[{
            "body": body, "id": 8, "user": BOT, "updated_at": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
        }]]))
        request.unlink()
        checked = self.run_script("select")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertFalse(request.exists())
        self.assertFalse((self.folder / "output").exists())

        next_base = "e" * 40
        refreshed = self.run_script(
            "select", GITHUB_EVENT_NAME="push", GITHUB_SHA=next_base,
            TEST_BASE=json.dumps({"object": {"sha": next_base}}),
            TEST_MERGE=json.dumps({"parents": [{"sha": next_base}, {"sha": HEAD}], "tree": {"sha": TREE}}),
        )
        self.assertEqual(refreshed.returncode, 0, refreshed.stderr)
        self.assertIn("OpenTofu preview is stale", request.read_text())
        self.assertIn(f"base={next_base}", (self.folder / "output").read_text())

    def test_publisher_reports_failed_stack_and_leaves_user_marker_untouched(self):
        (self.folder / "comments").write_text(json.dumps([[{
            "body": "<!-- opentofu-preview -->\nFake", "id": 3, "user": {**BOT, "id": 7},
        }]]))
        published = self.run_script("publish", "missing-artifacts")
        self.assertEqual(published.returncode, 0, published.stderr)
        endpoint, _, method, _, body = json.loads((self.folder / "request").read_text())
        self.assertEqual((endpoint, method), (f"repos/{REPO}/issues/12/comments", "POST"))
        self.assertIn(f"{ZONE_STACK} · failed", body)
        self.assertIn("Planning failed or did not finish.", body)

    def test_delete_preview_displays_delete_and_exact_stack_opt_in(self):
        self.write_artifact({
            "tree": TREE, "status": "changes", "fingerprint": "e" * 64, "delete": True,
            "summary": "**Delete** <code>cloudflare_dns_record.fixture</code>",
        })
        published = self.run_script("publish", "artifacts")
        self.assertEqual(published.returncode, 0, published.stderr)
        body = self.published_body()
        evidence = json.loads(body.splitlines()[1][len("<!-- opentofu-evidence "):-len(" -->")])
        preview_id = evidence["stacks"][ZONE_STACK]["preview_id"]
        self.assertIn("**Delete** <code>cloudflare_dns_record.fixture</code>", body)
        self.assertIn(f"/opentofu-allow-delete {ZONE_STACK} {preview_id}", body)

    def test_single_downloaded_artifact_displays_exact_delete_opt_in(self):
        self.write_artifact({
            "stack_id": ZONE_STACK, "tree": TREE, "status": "changes", "fingerprint": "e" * 64, "delete": True,
            "summary": "**Delete** <code>cloudflare_dns_record.fixture</code>",
        }, name=None)
        published = self.run_script("publish", "artifacts")
        self.assertEqual(published.returncode, 0, published.stderr)
        body = self.published_body()
        evidence = json.loads(body.splitlines()[1][len("<!-- opentofu-evidence "):-len(" -->")])
        preview_id = evidence["stacks"][ZONE_STACK]["preview_id"]
        self.assertIn("**Delete** <code>cloudflare_dns_record.fixture</code>", body)
        self.assertIn(f"/opentofu-allow-delete {ZONE_STACK} {preview_id}", body)

    def test_expired_preview_can_be_refreshed_for_the_same_head_and_base(self):
        self.write_artifact({
            "tree": TREE, "status": "changes", "fingerprint": "e" * 64, "delete": True,
            "summary": "**Delete** <code>cloudflare_dns_record.fixture</code>",
        })
        published = self.run_script("publish", "artifacts")
        self.assertEqual(published.returncode, 0, published.stderr)
        (self.folder / "comments").write_text(json.dumps([[{
            "body": self.published_body(), "id": 8, "user": BOT, "updated_at": "2020-01-01T00:00:00Z",
        }]]))
        checked = self.run_script("select", artifact_expires=datetime.now(timezone.utc) - timedelta(seconds=1))
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn(f"head={HEAD}", (self.folder / "output").read_text())
        self.assertIn("OpenTofu preview is stale", (self.folder / "request").read_text())

    def test_different_test_merge_is_not_deduplicated_for_same_head_and_base(self):
        self.write_artifact({
            "tree": TREE, "status": "no-changes", "fingerprint": "e" * 64, "summary": "No DNS changes.",
        })
        published = self.run_script("publish", "artifacts")
        self.assertEqual(published.returncode, 0, published.stderr)
        (self.folder / "comments").write_text(json.dumps([[{"body": self.published_body(), "id": 8, "user": BOT}]]))
        next_merge = "f" * 40
        checked = self.run_script("select", TEST_PULL=json.dumps({**PULL, "merge_commit_sha": next_merge}))
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn(f"merge={next_merge}", (self.folder / "output").read_text())

    def test_main_push_marks_retargeted_pr_stale_without_planning(self):
        (self.folder / "comments").write_text(json.dumps([[{
            "body": "<!-- opentofu-preview -->\nPublished preview", "id": 8, "user": BOT,
        }]]))
        checked = self.run_script(
            "select", GITHUB_EVENT_NAME="push",
            TEST_PULL=json.dumps({**PULL, "base": {**PULL["base"], "ref": "development"}}),
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn("OpenTofu previews require a PR targeting main.", (self.folder / "request").read_text())
        self.assertFalse((self.folder / "output").exists())

    def stale_test_merge(self):
        # Right after a merge to main, GitHub can still report a test merge built on the previous main tip.
        old = "e" * 40
        return old, {
            old: {"parents": [{"sha": "9" * 40}, {"sha": HEAD}], "tree": {"sha": TREE}},
            MERGE: {"parents": [{"sha": BASE}, {"sha": HEAD}], "tree": {"sha": TREE}},
        }

    def test_refresh_waits_for_github_to_rebuild_the_test_merge(self):
        old, merges = self.stale_test_merge()
        checked = self.run_script(
            "select", GITHUB_EVENT_NAME="push", PREVIEW_POLL_SECONDS="0", TEST_MERGES=json.dumps(merges),
            TEST_PULLS=json.dumps([{**PULL, "merge_commit_sha": old}] * 2 + [PULL]),
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(self.outputs()["merge"], MERGE)
        self.assertEqual(set(self.matrix()), set(REGISTRY))

    def test_test_merge_with_other_parents_marks_the_preview_stale_without_planning(self):
        (self.folder / "comments").write_text(json.dumps([[{
            "body": "<!-- opentofu-preview -->\nPublished preview", "id": 8, "user": BOT,
        }]]))
        old, merges = self.stale_test_merge()
        checked = self.run_script(
            "select", GITHUB_EVENT_NAME="push", PREVIEW_POLL_SECONDS="0", TEST_MERGES=json.dumps(merges),
            TEST_PULLS=json.dumps([{**PULL, "merge_commit_sha": old}]),
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertFalse((self.folder / "output").exists())
        self.assertGreater(int((self.folder / "pull-reads").read_text()), 2)
        stale = self.published_body()
        self.assertIn("OpenTofu preview is stale", stale)
        self.assertIn("Update the PR branch", stale)

    def test_merge_conflict_marks_the_preview_stale_without_waiting(self):
        (self.folder / "comments").write_text(json.dumps([[{
            "body": "<!-- opentofu-preview -->\nPublished preview", "id": 8, "user": BOT,
        }]]))
        checked = self.run_script(
            "select", PREVIEW_POLL_SECONDS="0",
            TEST_PULLS=json.dumps([{**PULL, "mergeable": False, "merge_commit_sha": None}]),
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertFalse((self.folder / "output").exists())
        self.assertEqual((self.folder / "pull-reads").read_text(), "1")
        self.assertIn("Resolve the merge conflicts", self.published_body())

    def edited_event(self, changes):
        (self.folder / "event").write_text(json.dumps({
            "action": "edited", "changes": changes, "pull_request": PULL, "sender": USER,
        }))

    def test_title_or_body_edit_does_not_start_plans_or_touch_the_comment(self):
        (self.folder / "comments").write_text(json.dumps([[{
            "body": "<!-- opentofu-preview -->\nPublished preview", "id": 8, "user": BOT,
        }]]))
        for changes in ({"title": {"from": "Old title"}}, {"body": {"from": "Old body"}}):
            with self.subTest(changes=changes):
                self.edited_event(changes)
                checked = self.run_script("select")
                self.assertEqual(checked.returncode, 0, checked.stderr)
                self.assertFalse((self.folder / "request").exists())
                self.assertFalse((self.folder / "output").exists())

    def test_base_change_re_previews_the_pr(self):
        self.edited_event({"base": {"ref": {"from": "development"}, "sha": {"from": "e" * 40}}})
        checked = self.run_script("select")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(self.outputs()["merge"], MERGE)
        self.assertEqual(set(self.matrix()), set(REGISTRY))

    def test_delayed_event_cannot_modify_the_comment_or_plan_for_newer_head(self):
        (self.folder / "comments").write_text(json.dumps([[{
            "body": "<!-- opentofu-preview -->\nPublished preview", "id": 8, "user": BOT,
        }]]))
        checked = self.run_script(
            "select", TEST_PULL=json.dumps({**PULL, "head": {**PULL["head"], "sha": "f" * 40}}),
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertFalse((self.folder / "request").exists())
        self.assertFalse((self.folder / "output").exists())


class EmptyRegistryPreviewTests(PreviewHarness):
    registry = {}

    def test_no_registered_stack_selects_no_preview_without_failing(self):
        checked = self.run_script("select")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertFalse((self.folder / "output").exists())
        self.assertFalse((self.folder / "request").exists())

    def test_publishing_with_no_registered_stack_fails_without_commenting(self):
        published = self.run_script("publish", "artifacts")
        self.assertNotEqual(published.returncode, 0)
        self.assertNotIn("Traceback", published.stderr)
        self.assertFalse((self.folder / "request").exists())


NEW_STACK = "example-net-zone"
NEW_ENTRY = {
    "root": "stacks/cloudflare/zone/example.net",
    "state_identity": "cloudflare-zone-example-net",
    "credential_profile": "cloudflare-zone",
}


class NewStackPreviewTests(PreviewHarness):
    proposed = {**REGISTRY, NEW_STACK: NEW_ENTRY}

    def test_defaults_reject_collisions_and_rebinding_before_planning(self):
        for name, entry, reason in (
            (NEW_STACK, {**NEW_ENTRY, "root": REGISTRY[ZONE_STACK]["root"]}, "root"),
            (NEW_STACK, {**NEW_ENTRY, "state_identity": REGISTRY[ZONE_STACK]["state_identity"]}, "state_identity"),
            (NEW_STACK, {**NEW_ENTRY, "credential_profile": "github-repositories"}, "credential_profile"),
            (ZONE_STACK, NEW_ENTRY, "binding"),
        ):
            with self.subTest(reason=reason):
                checked = self.run_script("select", TEST_PR_REGISTRY=json.dumps({**REGISTRY, name: entry}),
                                          **self.defaults())
                self.assertNotEqual(checked.returncode, 0)
                self.assertIn(reason, checked.stderr)

    def test_custom_default_selects_only_trusted_plan_environment(self):
        config = self.folder / "custom.json"
        config.write_text(json.dumps({
            "stack_defaults": {"credential_profile": "example"},
            "credential_profiles": {"example": {
                "plan_environment": "isolated-plan", "apply_environment": "isolated-deploy",
                "variables": {"EXAMPLE_TOKEN": "SERVICE_TOKEN"},
            }},
        }))
        entry = {"root": NEW_ENTRY["root"], "state_identity": NEW_ENTRY["state_identity"]}
        checked = self.run_script("select", TEST_PR_REGISTRY=json.dumps({**REGISTRY, NEW_STACK: entry}),
                                  OPENTOFU_CLIENT_CONFIG=str(config))
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(self.matrix()[NEW_STACK]["plan_environment"], "isolated-plan")
        self.assertNotIn("isolated-deploy", self.outputs()["matrix"])

    def test_default_allows_only_preapproved_new_stack(self):
        config = self.folder / "custom.json"
        binding = {key: NEW_ENTRY[key] for key in ("root", "state_identity")}
        config.write_text(json.dumps({
            "stack_defaults": {"credential_profile": "example"},
            "credential_profiles": {"example": {
                "plan_environment": "isolated-plan", "apply_environment": "isolated-deploy",
                "variables": {}, "allowed_stacks": {NEW_STACK: binding},
            }},
        }))
        for change in ({"state_identity": "other"}, {"root": "stacks/other"}, {}):
            registry = {**REGISTRY, NEW_STACK: {**binding, **change}}
            checked = self.run_script("select", TEST_PR_REGISTRY=json.dumps(registry),
                                      OPENTOFU_CLIENT_CONFIG=str(config))
            if change:
                self.assertNotEqual(checked.returncode, 0, change)
            else:
                self.assertEqual(checked.returncode, 0, checked.stderr)
                self.assertEqual(self.matrix()[NEW_STACK]["credential_profile"], "example")

    def test_privileged_profile_cannot_be_selected_without_a_default(self):
        config = self.folder / "custom.json"
        profile = {"plan_environment": "isolated-plan", "apply_environment": "isolated-deploy",
                   "variables": {}}
        config.write_text(json.dumps({"credential_profiles": {"privileged": profile}}))
        registry = {**REGISTRY, NEW_STACK: {**NEW_ENTRY, "credential_profile": "privileged"}}
        checked = self.run_script("select", TEST_PR_REGISTRY=json.dumps(registry),
                                  OPENTOFU_CLIENT_CONFIG=str(config))
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertNotIn(NEW_STACK, self.matrix())
        self.assertNotIn("isolated-plan", self.outputs()["matrix"])

    def test_plan_environment_cannot_reuse_a_deployment_environment(self):
        config = self.folder / "custom.json"
        config.write_text(json.dumps({"credential_profiles": {"example": {
            "plan_environment": "tofu-apply", "apply_environment": "isolated-deploy", "variables": {},
        }}}))
        checked = self.run_script("select", OPENTOFU_CLIENT_CONFIG=str(config))
        self.assertNotEqual(checked.returncode, 0)
        self.assertIn("separate", checked.stderr)

    def defaults(self):
        path = self.folder / "defaults.json"
        path.write_text('{"stack_defaults":{"credential_profile":"cloudflare-zone"}}')
        return {"OPENTOFU_CLIENT_CONFIG": str(path)}

    def test_minimal_registration_inherits_the_base_profile_once(self):
        entry = {key: NEW_ENTRY[key] for key in ("root", "state_identity")}
        checked = self.run_script("select", TEST_PR_REGISTRY=json.dumps({**REGISTRY, NEW_STACK: entry}),
                                  **self.defaults())
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(self.outputs()["count"], "3")
        self.assertEqual(self.matrix()[NEW_STACK]["credential_profile"], "cloudflare-zone")
        self.assertEqual(self.matrix()[NEW_STACK]["plan_environment"], "tofu-plan")

    def test_new_stack_from_the_test_merge_registry_is_planned_with_plan_credentials(self):
        checked = self.run_script("select")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        matrix = self.matrix()
        self.assertEqual(list(matrix), [*REGISTRY, NEW_STACK])
        self.assertEqual(self.outputs()["count"], "3")
        self.assertEqual(matrix[NEW_STACK], {
            "id": NEW_STACK, "root": NEW_ENTRY["root"], "state_identity": NEW_ENTRY["state_identity"],
            "state_group": "opentofu-state-cloudflare-zone-example-net",
            "credential_profile": "cloudflare-zone", "plan_environment": "tofu-plan",
        })


    def test_registry_is_read_at_the_test_merge_not_the_pr_head(self):
        head_only = {**self.proposed, "head-only-zone": {**NEW_ENTRY, "root": "stacks/head", "state_identity": "head"}}
        checked = self.run_script("select", TEST_HEAD_REGISTRY=json.dumps(head_only))
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertNotIn("head-only-zone", self.matrix())
        self.assertIn(NEW_STACK, self.matrix())

    def test_pr_cannot_modify_or_remove_an_entry_main_already_has(self):
        proposed = {
            ZONE_STACK: {
                "root": "stacks/attacker", "state_identity": "attacker", "credential_profile": "github-repositories",
                "plan_environment": "tofu-apply",
            },
            NEW_STACK: NEW_ENTRY,
        }
        checked = self.run_script("select", TEST_PR_REGISTRY=json.dumps(proposed))
        self.assertEqual(checked.returncode, 0, checked.stderr)
        matrix = self.matrix()
        self.assertEqual(list(matrix), [ZONE_STACK, REPOSITORIES_STACK, NEW_STACK])
        for stack_id, entry in REGISTRY.items():
            self.assertEqual(
                {field: matrix[stack_id][field] for field in entry}, entry,
            )

    def test_preview_matrix_never_carries_the_apply_environment(self):
        proposed = {**REGISTRY, NEW_STACK: {
            **NEW_ENTRY, "plan_environment": "tofu-apply", "apply_environment": "tofu-apply",
        }}
        checked = self.run_script("select", TEST_PR_REGISTRY=json.dumps(proposed))
        self.assertEqual(checked.returncode, 0, checked.stderr)
        for entry in self.matrix().values():
            self.assertEqual(entry["plan_environment"], "tofu-plan")
            self.assertNotIn("apply_environment", entry)
            self.assertNotIn("tofu-apply", json.dumps(entry))

    def test_invalid_and_colliding_new_entries_are_rejected_in_the_comment_not_planned(self):
        rejected = {
            "outside-root": {**NEW_ENTRY, "root": "modules/zone", "state_identity": "outside-root"},
            "parent-root": {**NEW_ENTRY, "root": "stacks/../modules", "state_identity": "parent-root"},
            "pr-only-profile": {**NEW_ENTRY, "root": "stacks/pr-only", "state_identity": "pr-only",
                                "credential_profile": "cloudflare-admin"},
            "Bad_ID": {**NEW_ENTRY, "root": "stacks/bad", "state_identity": "bad-id"},
            "bad-identity": {**NEW_ENTRY, "root": "stacks/bad-identity", "state_identity": "Bad Identity"},
            "same-root-as-main": {**NEW_ENTRY, "root": REGISTRY[ZONE_STACK]["root"] + "/", "state_identity": "unique"},
            "same-state-as-main": {**NEW_ENTRY, "root": "stacks/unique",
                                   "state_identity": REGISTRY[REPOSITORIES_STACK]["state_identity"]},
            "twin-one": {**NEW_ENTRY, "root": "stacks/twin", "state_identity": "twin-one"},
            "twin-two": {**NEW_ENTRY, "root": "stacks/twin", "state_identity": "twin-two"},
            "state-one": {**NEW_ENTRY, "root": "stacks/state-one", "state_identity": "shared-state"},
            "state-two": {**NEW_ENTRY, "root": "stacks/state-two", "state_identity": "shared-state"},
            "not-an-object": ["stacks/list"],
        }
        proposed = json.dumps({**self.proposed, **rejected})
        checked = self.run_script("select", TEST_PR_REGISTRY=proposed)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(list(self.matrix()), [*REGISTRY, NEW_STACK])

        published = self.run_script("publish", "missing-artifacts", TEST_PR_REGISTRY=proposed)
        self.assertEqual(published.returncode, 0, published.stderr)
        body = self.published_body()
        for name in rejected:
            if name != "Bad_ID":
                self.assertIn(f"#### `{name}` · rejected", body)
        self.assertIn("#### Malformed stack ID · rejected", body)
        self.assertNotIn("Bad_ID", body)
        self.assertEqual(body.count("already used by a stack on `main` or by another new stack"), 6)
        self.assertEqual(body.count("a credential profile defined on `main`"), 6)
        evidence = json.loads(body.splitlines()[1][len("<!-- opentofu-evidence "):-len(" -->")])
        self.assertEqual(set(evidence["stacks"]), {*REGISTRY, NEW_STACK})

    def test_unreadable_test_merge_registry_still_previews_main_stacks(self):
        for registry in ("missing", "[]", "not json"):
            with self.subTest(registry=registry):
                (self.folder / "output").unlink(missing_ok=True)
                checked = self.run_script("select", TEST_PR_REGISTRY=registry)
                self.assertEqual(checked.returncode, 0, checked.stderr)
                self.assertEqual(list(self.matrix()), list(REGISTRY))
                published = self.run_script("publish", "missing-artifacts", TEST_PR_REGISTRY=registry)
                self.assertEqual(published.returncode, 0, published.stderr)
                self.assertIn("#### `opentofu-stacks.json` · rejected", self.published_body())

    def test_new_stack_preview_is_published_as_comparable_evidence(self):
        self.write_artifact({
            "tree": TREE, "status": "changes", "fingerprint": "e" * 64, "summary": "Create the zone records.",
        }, f"preview-12-1-{NEW_STACK}")
        published = self.run_script("publish", "artifacts")
        self.assertEqual(published.returncode, 0, published.stderr)
        body = self.published_body()
        evidence = json.loads(body.splitlines()[1][len("<!-- opentofu-evidence "):-len(" -->")])
        self.assertEqual(
            {key: evidence["stacks"][NEW_STACK][key] for key in ("status", "state_identity", "fingerprint")},
            {"status": "changes", "state_identity": NEW_ENTRY["state_identity"], "fingerprint": "e" * 64},
        )
        self.assertIn(f"#### {NEW_STACK} · changes", body)

    def test_retained_new_stack_evidence_is_not_replanned(self):
        for stack_id in self.proposed:
            self.write_artifact({
                "tree": TREE, "status": "no-changes", "fingerprint": None, "summary": "No changes.",
            }, f"preview-12-1-{stack_id}")
        published = self.run_script("publish", "artifacts")
        self.assertEqual(published.returncode, 0, published.stderr)
        (self.folder / "comments").write_text(json.dumps([[{"body": self.published_body(), "id": 8, "user": BOT}]]))
        (self.folder / "request").unlink()
        checked = self.run_script("select")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertFalse((self.folder / "output").exists())
        self.assertFalse((self.folder / "request").exists())


    def test_many_rejected_entries_fit_in_one_comment(self):
        proposed = json.dumps({**self.proposed, **{
            f"bad-{index}": {**NEW_ENTRY, "credential_profile": "unknown"} for index in range(500)
        }})
        published = self.run_script("publish", "missing-artifacts", TEST_PR_REGISTRY=proposed)
        self.assertEqual(published.returncode, 0, published.stderr)
        body = self.published_body()
        self.assertEqual(body.count(" · rejected"), 20)
        self.assertIn("480 more new registry entries were rejected and not planned.", body)


class RemovedStackPreviewTests(PreviewHarness):
    proposed = {ZONE_STACK: REGISTRY[ZONE_STACK]}

    def test_removed_stack_is_still_previewed_from_main(self):
        checked = self.run_script("select")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(self.matrix()[REPOSITORIES_STACK]["root"], REGISTRY[REPOSITORIES_STACK]["root"])


class FirstStackPreviewTests(PreviewHarness):
    """Main has no stacks yet, as before the first stack registration."""

    registry = {}
    proposed = {NEW_STACK: NEW_ENTRY}

    def test_first_stack_is_previewed(self):
        checked = self.run_script("select")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(list(self.matrix()), [NEW_STACK])

    def test_only_rejected_entries_select_the_comment_without_planning(self):
        proposed = json.dumps({"bad": {**NEW_ENTRY, "credential_profile": "unknown"}})
        checked = self.run_script("select", TEST_PR_REGISTRY=proposed)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(self.outputs()["count"], "0")
        self.assertEqual(self.outputs()["head"], HEAD)
        published = self.run_script("publish", "artifacts", TEST_PR_REGISTRY=proposed)
        self.assertEqual(published.returncode, 0, published.stderr)
        self.assertIn("#### `bad` · rejected", self.published_body())


class RenderTests(PreviewHarness):
    """The plan job renders from the verified test merge checkout."""

    def render(self, stack_id, proposed, data=None):
        checkout = self.folder / "proposed"
        git = ["git", "-C", str(checkout), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        checkout.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(checkout)], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "base"], check=True)
        subprocess.run([*git, "checkout", "-q", "-b", "pr"], check=True)
        (checkout / "opentofu-stacks.json").write_text(json.dumps(proposed))
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "pr"], check=True)
        subprocess.run([*git, "checkout", "-q", "main"], check=True)
        subprocess.run([*git, "merge", "-q", "--no-ff", "-m", "merge", "pr"], check=True)
        merge, base, head = subprocess.check_output(
            ["git", "-C", str(checkout), "show", "-s", "--format=%H %P", "HEAD"], text=True,
        ).split()
        plan = self.folder / "plan.json"
        plan.write_text(json.dumps(data or {
            "format_version": "1.2", "terraform_version": "1.13.11", "errored": False, "resource_changes": [],
        }))
        rendered = self.run_script(
            "render", str(plan), str(checkout), STACK_ID=stack_id, PREVIEW_MERGE=merge, PREVIEW_BASE=base,
            PREVIEW_HEAD=head, TF_VAR_shared_state_passphrase="key",
        )
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        return json.loads(rendered.stdout), plan

    def fingerprint(self, plan, identity):
        sys.path.insert(0, str(self.script.parents[2] / "scripts"))
        from plan_fingerprint import fingerprint
        return fingerprint(plan, identity, "key")

    def test_new_stack_renders_with_its_test_merge_state_identity(self):
        result, plan = self.render(NEW_STACK, {**REGISTRY, NEW_STACK: NEW_ENTRY})
        self.assertEqual(result["stack_id"], NEW_STACK)
        self.assertEqual(result["fingerprint"], self.fingerprint(plan, NEW_ENTRY["state_identity"]))

    def test_existing_stack_renders_with_mains_state_identity(self):
        result, plan = self.render(ZONE_STACK, {ZONE_STACK: {**REGISTRY[ZONE_STACK], "state_identity": "attacker"}})
        self.assertEqual(result["fingerprint"], self.fingerprint(plan, REGISTRY[ZONE_STACK]["state_identity"]))
        self.assertNotEqual(result["fingerprint"], self.fingerprint(plan, "attacker"))

    def test_turning_off_pages_previews_both_deletes_with_the_delete_opt_in(self):
        from test_github_reviewed_apply import environment_delete, pages_delete, website_plan

        result, _ = self.render(REPOSITORIES_STACK, REGISTRY, website_plan(pages_delete(), environment_delete()))
        self.assertEqual((result["status"], result["delete"], result["repository_risk"]), ("changes", True, False))
        summary = result["summary"]
        self.assertIn("**Delete** <code>&quot;github&#95;repository&#95;pages.website&quot;</code>", summary)
        self.assertIn("- <code>&quot;repository&quot;</code>: "
                      "<code>&quot;example-org.github.io&quot;</code> → <code>null</code>", summary)
        self.assertIn("**Delete** <code>&quot;github&#95;repository&#95;environment.website&#95;github&#95;pages&quot;</code>", summary)
        self.assertIn("- <code>&quot;environment&quot;</code>: <code>&quot;github-pages&quot;</code> → <code>null</code>", summary)
        self.assertIn("- <code>&quot;repository&quot;</code>: "
                      "<code>&quot;example-org.github.io&quot;</code> → <code>null</code>", summary)

        # Publish against the harness's test merge, whose tree stands in for the rendered checkout's.
        self.write_artifact({**result, "tree": TREE}, f"preview-12-1-{REPOSITORIES_STACK}")
        published = self.run_script("publish", "artifacts")
        self.assertEqual(published.returncode, 0, published.stderr)
        body = self.published_body()
        evidence = json.loads(body.splitlines()[1][len("<!-- opentofu-evidence "):-len(" -->")])
        preview_id = evidence["stacks"][REPOSITORIES_STACK]["preview_id"]
        self.assertIn(summary.rstrip(), body)
        self.assertIn(f"```text\n/opentofu-allow-delete {REPOSITORIES_STACK} {preview_id}\n```", body)
        self.assertNotIn("/opentofu-allow-repository-risk", body)

    def test_turning_dependency_security_settings_on_previews_readable_routine_changes(self):
        from test_github_reviewed_apply import security_plan, security_setting

        data = security_plan(
            security_setting("github_repository_vulnerability_alerts", ["update"], False, True),
            security_setting("github_repository_dependabot_security_updates", ["create"], None, True),
        )
        result, _ = self.render(REPOSITORIES_STACK, REGISTRY, data)
        self.assertEqual((result["status"], result["delete"], result["repository_risk"]), ("changes", False, False))
        self.assertEqual(result["summary"].strip(), "\n".join((
            "**Update** <code>&quot;github&#95;repository&#95;vulnerability&#95;alerts.website&quot;</code>",
            "- <code>&quot;enabled&quot;</code>: <code>false</code> → <code>true</code>",
            "",
            "**Create** <code>&quot;github&#95;repository&#95;dependabot&#95;security&#95;updates.website&quot;</code>",
            "- <code>&quot;enabled&quot;</code>: <code>null</code> → <code>true</code>",
            "- <code>&quot;repository&quot;</code>: <code>null</code> → "
            "<code>&quot;example-org.github.io&quot;</code>",
        )))

    def test_turning_dependency_security_settings_off_previews_with_the_repository_risk_opt_in(self):
        from test_github_reviewed_apply import security_plan, security_setting

        data = security_plan(
            security_setting("github_repository_vulnerability_alerts", ["delete"], True, None),
            security_setting("github_repository_dependabot_security_updates", ["update"], True, False),
        )
        result, _ = self.render(REPOSITORIES_STACK, REGISTRY, data)
        self.assertEqual((result["status"], result["repository_risk"]), ("changes", True))
        summary = result["summary"]
        self.assertIn("**Delete** <code>&quot;github&#95;repository&#95;vulnerability&#95;alerts.website&quot;</code>\n"
                      "- <code>&quot;enabled&quot;</code>: <code>true</code> → <code>null</code>", summary)
        self.assertIn("**Update** <code>&quot;github&#95;repository&#95;dependabot&#95;security&#95;updates.website"
                      "&quot;</code>\n- <code>&quot;enabled&quot;</code>: <code>true</code> → <code>false</code>\n",
                      summary + "\n")

        self.write_artifact({**result, "tree": TREE}, f"preview-12-1-{REPOSITORIES_STACK}")
        published = self.run_script("publish", "artifacts")
        self.assertEqual(published.returncode, 0, published.stderr)
        body = self.published_body()
        evidence = json.loads(body.splitlines()[1][len("<!-- opentofu-evidence "):-len(" -->")])
        preview_id = evidence["stacks"][REPOSITORIES_STACK]["preview_id"]
        self.assertIn(f"```text\n/opentofu-allow-repository-risk {REPOSITORIES_STACK} {preview_id}\n```", body)


WORKFLOW_FILE = ".github/workflows/opentofu-preview.yml"
ZONE_FILE = f"{REGISTRY[ZONE_STACK]['root']}/main.tf"
# A caller workflow: it calls the platform's reusable workflows.
CALLER = """on: pull_request_target
jobs:
  preview:
    uses: rm-industries/opentofu-platform/.github/workflows/opentofu-preview.yml@v0.1.0
"""
# A workflow that has nothing to do with OpenTofu.
SITE_BUILD = """on: push
jobs:
  build:
    runs-on: ubuntu-24.04
    steps:
      - run: make site
"""
SITE_FILE = ".github/workflows/site.yml"


class PolicyFirstPreviewTests(PreviewHarness):
    """Previews run main's workflows and platform tag, so a PR that changes them and stack configuration together
    would be judged by the wrong policy."""

    def select_with_changes(self, *files, contents=None, **overrides):
        changes = [file if isinstance(file, dict) else {"filename": file} for file in files]
        pull = {**PULL, "changed_files": len(changes), **overrides.pop("pull", {})}
        if contents is None:
            contents = {f"{WORKFLOW_FILE}@{BASE}": CALLER, f"{WORKFLOW_FILE}@{HEAD}": CALLER + "# changed\n"}
        return self.run_script(
            "select", TEST_PULL=json.dumps(pull), TEST_FILES=json.dumps([changes]),
            TEST_CONTENTS=json.dumps(contents), **overrides,
        )

    def test_a_pr_changing_behaviour_inputs_and_stack_configuration_fails_with_land_the_policy_change_first(self):
        checked = self.select_with_changes(WORKFLOW_FILE, "opentofu-client.json", ZONE_FILE)
        self.assertNotEqual(checked.returncode, 0)
        self.assertIn("land the policy change first", checked.stderr)
        self.assertFalse((self.folder / "output").exists())
        endpoint, _, method, _, body = json.loads((self.folder / "request").read_text())
        self.assertEqual((endpoint, method), (f"repos/{REPO}/issues/12/comments", "POST"))
        body = body[len("body="):]
        self.assertTrue(body.startswith("<!-- opentofu-preview -->\n"))
        self.assertNotIn("opentofu-evidence", body)
        self.assertIn("land the policy change first", body)
        for path in (WORKFLOW_FILE, "opentofu-client.json", ZONE_FILE):
            self.assertIn(f"`{path}`", body)
        self.assertLess(body.index(WORKFLOW_FILE), body.index(ZONE_FILE))

    def test_a_policy_only_pr_is_previewed(self):
        for files in ((WORKFLOW_FILE,), ("opentofu-client.json", "README.md")):
            with self.subTest(files=files):
                checked = self.select_with_changes(*files)
                self.assertEqual(checked.returncode, 0, checked.stderr)
                self.assertEqual(list(self.matrix()), list(REGISTRY))
                (self.folder / "output").unlink()

    def test_a_configuration_only_pr_is_previewed(self):
        checked = self.select_with_changes(ZONE_FILE, f"{REGISTRY[REPOSITORIES_STACK]['root']}/main.tf", "README.md")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(list(self.matrix()), list(REGISTRY))
        self.assertFalse((self.folder / "request").exists())

    def test_a_new_stack_with_a_workflow_change_must_land_the_workflow_first(self):
        proposed = {**REGISTRY, NEW_STACK: NEW_ENTRY}
        new_file = f"{NEW_ENTRY['root']}/main.tf"
        checked = self.select_with_changes(
            "opentofu-stacks.json", new_file, TEST_PR_REGISTRY=json.dumps(proposed),
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn(NEW_STACK, self.matrix())
        checked = self.select_with_changes(
            "opentofu-stacks.json", new_file, WORKFLOW_FILE, TEST_PR_REGISTRY=json.dumps(proposed),
        )
        self.assertIn("land the policy change first", checked.stderr)
        self.assertIn(f"`{new_file}`", self.published_body())

    def test_registration_and_client_settings_must_land_separately(self):
        checked = self.select_with_changes(
            "opentofu-client.json", "opentofu-stacks.json",
            TEST_PR_REGISTRY=json.dumps({**REGISTRY, NEW_STACK: NEW_ENTRY}),
        )
        self.assertIn("land the policy change first", checked.stderr)
        self.assertIn("`opentofu-stacks.json`", self.published_body())

    def test_policy_first_precedes_validation_against_the_old_default(self):
        config = self.folder / "client.json"
        config.write_text('{"stack_defaults":{"credential_profile":"cloudflare-zone"}}')
        proposed = {**REGISTRY, NEW_STACK: {**NEW_ENTRY, "credential_profile": "new-profile"}}
        checked = self.select_with_changes(
            "opentofu-client.json", ZONE_FILE, OPENTOFU_CLIENT_CONFIG=str(config),
            TEST_PR_REGISTRY=json.dumps(proposed),
        )
        self.assertIn("land the policy change first", checked.stderr)
        self.assertFalse((self.folder / "output").exists())

    def test_a_rename_counts_on_both_sides(self):
        checked = self.select_with_changes({"filename": WORKFLOW_FILE, "previous_filename": ZONE_FILE})
        self.assertIn("land the policy change first", checked.stderr)

    def test_a_path_that_only_shares_a_stack_roots_prefix_is_not_stack_configuration(self):
        checked = self.select_with_changes(WORKFLOW_FILE, REGISTRY[ZONE_STACK]["root"] + "-notes.md")
        self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_a_workflow_that_does_not_call_the_platform_is_not_a_behaviour_input(self):
        checked = self.select_with_changes(
            {"filename": SITE_FILE, "status": "modified"}, ZONE_FILE,
            contents={f"{SITE_FILE}@{BASE}": SITE_BUILD, f"{SITE_FILE}@{HEAD}": SITE_BUILD + "# changed\n"},
        )
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(list(self.matrix()), list(REGISTRY))
        self.assertFalse((self.folder / "request").exists())

    def test_a_workflow_that_starts_calling_the_platform_is_a_behaviour_input(self):
        checked = self.select_with_changes(
            {"filename": SITE_FILE, "status": "modified"}, ZONE_FILE,
            contents={f"{SITE_FILE}@{BASE}": SITE_BUILD, f"{SITE_FILE}@{HEAD}": CALLER},
        )
        self.assertIn("land the policy change first", checked.stderr)
        self.assertIn(f"`{SITE_FILE}`", self.published_body())

    def test_a_removed_caller_workflow_is_a_behaviour_input(self):
        checked = self.select_with_changes(
            {"filename": WORKFLOW_FILE, "status": "removed"}, ZONE_FILE, contents={f"{WORKFLOW_FILE}@{BASE}": CALLER},
        )
        self.assertIn("land the policy change first", checked.stderr)

    def test_an_added_caller_workflow_is_a_behaviour_input(self):
        checked = self.select_with_changes(
            {"filename": SITE_FILE, "status": "added"}, ZONE_FILE, contents={f"{SITE_FILE}@{HEAD}": CALLER},
        )
        self.assertIn("land the policy change first", checked.stderr)

    def test_an_unreadable_workflow_fails_closed(self):
        checked = self.select_with_changes({"filename": SITE_FILE, "status": "modified"}, ZONE_FILE, contents={})
        self.assertNotEqual(checked.returncode, 0)
        self.assertIn("could not read the changed workflow", checked.stderr)
        self.assertFalse((self.folder / "output").exists())

    def test_credential_profiles_in_the_client_are_not_behaviour_inputs(self):
        # Profiles reach a client only through the pinned platform tag, so a client file of that name changes nothing.
        for path in ("credential-profiles.json", ".github/ci/credential-profiles.json"):
            with self.subTest(path=path):
                checked = self.select_with_changes(path, ZONE_FILE)
                self.assertEqual(checked.returncode, 0, checked.stderr)
                (self.folder / "output").unlink()

    def test_shared_modules_are_stack_configuration(self):
        checked = self.select_with_changes("opentofu-client.json", "modules/zone/main.tf")
        self.assertIn("land the policy change first", checked.stderr)
        self.assertIn("`modules/zone/main.tf`", self.published_body())

    def test_a_rejected_new_entrys_root_is_stack_configuration(self):
        rejected = {**NEW_ENTRY, "credential_profile": "not-a-profile"}
        checked = self.select_with_changes(
            "opentofu-client.json", f"{rejected['root']}/main.tf",
            TEST_PR_REGISTRY=json.dumps({**REGISTRY, NEW_STACK: rejected}),
        )
        self.assertIn("land the policy change first", checked.stderr)
        self.assertIn(f"`{rejected['root']}/main.tf`", self.published_body())

    def test_a_removed_entrys_root_is_stack_configuration(self):
        remaining = {name: entry for name, entry in REGISTRY.items() if name != ZONE_STACK}
        checked = self.select_with_changes(
            "opentofu-client.json", ZONE_FILE, TEST_PR_REGISTRY=json.dumps(remaining),
        )
        self.assertIn("land the policy change first", checked.stderr)
        self.assertIn(f"`{ZONE_FILE}`", self.published_body())

    def test_a_rename_without_its_original_path_fails_closed(self):
        checked = self.select_with_changes({"filename": "notes.md", "status": "renamed"}, ZONE_FILE)
        self.assertNotEqual(checked.returncode, 0)
        self.assertFalse((self.folder / "output").exists())

    def test_an_incomplete_file_list_fails_closed(self):
        checked = self.select_with_changes(WORKFLOW_FILE, pull={"changed_files": 3001})
        self.assertNotEqual(checked.returncode, 0)
        self.assertIn("did not list every changed file", checked.stderr)
        self.assertFalse((self.folder / "output").exists())


if __name__ == "__main__":
    unittest.main()
