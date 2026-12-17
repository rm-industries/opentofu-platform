from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import contextmanager
from unittest.mock import patch


from registry_fixture import REPOSITORIES_STACK, WEBSITE_ENTRY, WEBSITE_STACK, ZONE_STACK, registered_stacks
import deployment
import merge_approval as approval
from preview import compact
from stacks import load_stacks
from test_stack_preview import BASE, HEAD, MERGE, NEW_ENTRY, NEW_STACK, REPO, TREE, USER, PreviewHarness


@contextmanager
def patch_api(**kwargs):
    """Stand in for `gh api`, for direct calls and for paginated lists alike."""
    with patch.object(approval, "api", **kwargs) as fake, patch.object(deployment, "api", fake):
        yield fake


class MergeApprovalTest(unittest.TestCase):
    def test_cli_holds_a_plan_without_approval_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            provenance = Path(directory, "provenance.json")
            provenance.write_text(json.dumps({"fingerprint": None, "policy": "delete"}))
            output = Path(directory, "output")
            result = subprocess.run(
                [sys.executable, approval.__file__, str(provenance)],
                env={**os.environ, "GITHUB_OUTPUT": str(output)},
                capture_output=True, text=True, check=True,
            )
            self.assertIn("held", result.stdout)
            self.assertEqual(output.read_text(), "authorized=false\n")

    def test_standard_merge_uses_real_parent_even_when_pull_base_is_old(self):
        base, head, after, tree = (character * 40 for character in "abcd")
        pull = {
            "number": 79, "merged": True, "merge_commit_sha": after,
            "base": {"ref": "main", "sha": "f" * 40, "repo": {"id": 19}},
            "head": {"sha": head, "repo": {"id": 19}},
        }
        responses = {
            f"commits/{after}/pulls?per_page=100": [[{"number": 79}]],
            "pulls/79": pull,
            f"git/commits/{after}": {"parents": [{"sha": base}, {"sha": head}], "tree": {"sha": tree}},
        }
        with patch.dict(os.environ, {"GITHUB_REPOSITORY_ID": "19", "GITHUB_SHA": after}), \
             patch.object(approval, "event", return_value={"before": base, "after": after, "ref": "refs/heads/main"}), \
             patch_api(side_effect=lambda endpoint, *_: responses[endpoint.split("/", 2)[2]]):
            self.assertEqual(approval.merged_pull("repos/test", after), (pull, base, head, tree))
            responses[f"git/commits/{after}"]["parents"][1]["sha"] = "f" * 40
            with self.assertRaises(approval.Hold):
                approval.merged_pull("repos/test", after)

    def test_preview_must_bind_the_visible_stack_to_the_exact_workflow_artifact(self):
        base, head, merge, tree = (character * 40 for character in "abcd")
        now = datetime(2026, 12, 1, 20, tzinfo=timezone.utc)
        stamp = (now - timedelta(hours=3, minutes=1)).isoformat()
        published = (now - timedelta(hours=3)).isoformat()
        digest = "e" * 64
        stack = {"id": ZONE_STACK, "state_identity": "cloudflare-zone-example-com"}
        evidence = {"version": 1, "head": head, "base": base, "merge": merge, "tree": tree,
                    "run_id": 41, "run_attempt": 2, "stacks": {ZONE_STACK: {
                        "status": "changes", "fingerprint": digest, "state_identity": "cloudflare-zone-example-com",
                    }}}
        item = evidence["stacks"][ZONE_STACK]
        item["preview_id"] = approval.sha256(compact([head, base, 41, 2, ZONE_STACK, digest]).encode())
        result = {"tree": tree, "status": "changes", "fingerprint": digest, "summary": "Sanitized DNS changes."}
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("preview.json", json.dumps(result))
        archive = archive.getvalue()
        body = (
            f"<!-- opentofu-preview -->\n<!-- opentofu-evidence {compact(evidence)} -->\n\n"
            f"### OpenTofu stack preview\n\nHead `{head}` · Base `{base}` · "
            "[Workflow run](https://github.com/test/repo/actions/runs/41/attempts/2)\n\n"
            f"#### {ZONE_STACK} · changes\n\n{result['summary']}\n\nPreview ID `{item['preview_id']}`"
        )
        comment = {"body": body, "updated_at": published}
        responses = {
            f"git/commits/{merge}": {"parents": [{"sha": base}, {"sha": head}], "tree": {"sha": tree}},
            "actions/workflows/opentofu-preview.yml": {"id": 5, "path": approval.PREVIEW_WORKFLOW},
            "actions/runs/41": {
                "id": 41, "workflow_id": 5, "path": approval.PREVIEW_WORKFLOW, "event": "push",
                "status": "completed", "conclusion": "success", "head_sha": base, "head_branch": "main", "run_attempt": 2,
                "repository": {"id": 19}, "head_repository": {"id": 19}, "run_started_at": stamp,
                "updated_at": published,
            },
            f"actions/runs/41/artifacts?name=preview-79-2-{ZONE_STACK}&per_page=100": [{"artifacts": [{
                "id": 45, "name": f"preview-79-2-{ZONE_STACK}", "expired": False, "created_at": stamp,
                "digest": "sha256:" + approval.sha256(archive),
                "expires_at": (now + timedelta(hours=21)).isoformat(),
            }]}],
        }
        with patch.dict(os.environ, {"GITHUB_REPOSITORY_ID": "19", "GITHUB_SERVER_URL": "https://github.com"}), \
             patch.object(approval, "existing_comment", return_value=comment), \
             patch_api(side_effect=lambda endpoint, *_: responses[endpoint.removeprefix("repos/test/repo/")]), \
             patch.object(approval, "download", return_value=archive):
            self.assertEqual(approval.reviewed_preview("test/repo", {"number": 79}, base, head, tree, stack, digest, now),
                             (datetime.fromisoformat(published), item["preview_id"]))
            with self.assertRaises(approval.Hold):
                approval.reviewed_preview("test/repo", {"number": 79}, base, head, tree, stack, digest,
                                          now + timedelta(hours=21))
            with self.assertRaisesRegex(approval.Hold, "fresh plan differs"):
                approval.reviewed_preview("test/repo", {"number": 79}, base, head, tree, stack, "f" * 64, now)
            run = responses["actions/runs/41"]
            run.update(event="pull_request_target", head_sha=head, head_branch="feature", pull_requests=[])
            pull = {"number": 79, "head": {"ref": "feature"}}
            self.assertEqual(approval.reviewed_preview("test/repo", pull, base, head, tree, stack, digest, now),
                             (datetime.fromisoformat(published), item["preview_id"]))
            for fields in ({"conclusion": "failure"}, {"run_attempt": 3}):
                with patch.dict(run, fields), self.assertRaises(approval.Hold):
                    approval.reviewed_preview("test/repo", pull, base, head, tree, stack, digest, now)
            run["head_branch"] = "unrelated"
            with self.assertRaises(approval.Hold):
                approval.reviewed_preview("test/repo", pull, base, head, tree, stack, digest, now)
            run["head_branch"] = "feature"
            comment["body"] = body.replace("Sanitized DNS changes.", "No detailed changes.")
            with self.assertRaises(approval.Hold):
                approval.reviewed_preview("test/repo", pull, base, head, tree, stack, digest, now)

    def test_approval_must_follow_the_current_preview_and_survive_dismissal(self):
        head = "a" * 40
        published = datetime(2026, 12, 1, 19, tzinfo=timezone.utc)
        author, reviewer = {"id": 11}, {"id": 12}
        pull = {"number": 79, "user": author, "merged_by": reviewer,
                "merged_at": (published + timedelta(minutes=5)).isoformat()}
        submitted = (published + timedelta(minutes=2)).isoformat()
        review = {"state": "APPROVED", "commit_id": head, "submitted_at": submitted, "user": reviewer}
        with patch_api(return_value=[[review]]), patch.object(approval, "eligible", return_value=True):
            self.assertIn("Eligible approval", approval.approved("test/repo", pull, head, published))
            with self.assertRaises(approval.Hold):
                approval.approved("test/repo", pull, head, published + timedelta(minutes=3))
        with patch_api(return_value=[[review], [{**review, "state": "DISMISSED"}]]), \
             patch.object(approval, "eligible", return_value=True):
            with self.assertRaises(approval.Hold):
                approval.approved("test/repo", pull, head, published)
            pull["merged_by"] = author
            self.assertIn("merged their own PR", approval.approved("test/repo", pull, head, published))
        with patch_api(return_value=[[review]]), patch.object(approval, "eligible", return_value=False):
            with self.assertRaises(approval.Hold):
                approval.approved("test/repo", pull, head, published)

    def test_delete_and_repository_risk_require_exact_opt_in(self):
        for command, stack in (
            ("delete", ZONE_STACK), ("repository-risk", REPOSITORIES_STACK), ("delete", WEBSITE_STACK),
            ("delete", "example"), ("repository-risk", "example"),
        ):
            with self.subTest(command=command):
                self.check_exact_opt_in(command, stack)

    def check_exact_opt_in(self, command, stack):
        head = "a" * 40
        published = datetime(2026, 12, 1, 19, tzinfo=timezone.utc)
        author, reviewer = {"id": 11}, {"id": 12}
        pull = {"number": 79, "user": author, "merged_by": author,
                "merged_at": (published + timedelta(minutes=5)).isoformat()}
        posted = (published + timedelta(minutes=2)).isoformat()
        token = f"/opentofu-allow-{command} {stack} {'e' * 64}"
        review = {"state": "APPROVED", "commit_id": head, "submitted_at": posted, "user": reviewer,
                  "node_id": "review", "body": f"Reviewed.\n{token}"}
        comment = {"user": author, "created_at": posted, "updated_at": posted, "body": token, "node_id": "comment"}

        def check(reviews=(), comments=(), allowed=True, edited=None, node_body=None):
            def api(endpoint, *args):
                if endpoint == "graphql":
                    is_review = args[-1] == "id=review"
                    self.assertIn("... on PullRequestReview" if is_review else "... on IssueComment", args[1])
                    item = review if is_review else comment
                    node = {"id": item["node_id"], "body": node_body or item["body"], "lastEditedAt": edited}
                    if is_review:
                        node["state"] = "APPROVED"
                    return {"data": {"node": node}}
                return [reviews if "/reviews?" in endpoint else comments]

            with patch_api(side_effect=api), patch.object(approval, "eligible", return_value=allowed):
                return approval.approved("test/repo", pull, head, published, token)

        self.assertIn("review", check(reviews=[review]))
        self.assertIn("author comment", check(comments=[comment]))
        with patch.dict(pull, merged_by=reviewer), self.assertRaises(approval.Hold):
            check(comments=[comment])
        for supplied in (
            {},
            {"reviews": [{**review, "body": "Approved"}]},
            {"reviews": [review, {**review, "state": "DISMISSED"}]},
            {"reviews": [review], "edited": pull["merged_at"]},
            {"reviews": [review], "allowed": False},
            {"comments": [{**comment, "body": token.replace(stack, "another-stack")}]},
            {"comments": [{**comment, "body": token[:-1] + "f"}]},
            {"comments": [{**comment, "created_at": published.isoformat()}]},
            {"comments": [{**comment, "updated_at": pull["merged_at"]}]},
            {"comments": [{**comment, "user": reviewer}]},
            {"comments": [comment], "allowed": False},
            {"comments": [comment], "edited": posted},
            {"comments": [comment], "node_body": "Different body"},
        ):
            with self.subTest(supplied=supplied), self.assertRaises(approval.Hold):
                check(**supplied)


class NewStackAutoApplyTest(PreviewHarness):
    """A PR that registers the first stack is previewed, so its matching post-merge plan can auto-apply."""

    registry = {}
    stack_id, entry = NEW_STACK, NEW_ENTRY
    proposed = {NEW_STACK: NEW_ENTRY}

    def test_matching_post_merge_plan_for_a_new_stack_is_authorized(self):
        self.check_authorization("routine")

    def test_clean_stack_matches_clean_preview(self):
        self.check_authorization("no-changes")

    def check_authorization(self, policy):
        digest = "e" * 64
        status = "no-changes" if policy == "no-changes" else "changes"
        result = {"tree": TREE, "status": status, "fingerprint": digest, "summary": "Stack preview.",
                  "delete": policy == "delete"}
        self.write_artifact(result, f"preview-12-1-{self.stack_id}")
        published = self.run_script("publish", "artifacts")
        self.assertEqual(published.returncode, 0, published.stderr)
        body = self.published_body()
        self.assertEqual(f"/opentofu-allow-delete {self.stack_id} " in body, policy == "delete")

        # After the merge, main's registry is the PR's test merge registry.
        registered_stacks(self, self.proposed)
        now = datetime(2026, 12, 1, 20, tzinfo=timezone.utc)
        started, posted, merged = (now - timedelta(hours=hours) for hours in (3, 2, 1))
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("preview.json", json.dumps({"stack_id": self.stack_id, **result}))
        archive = archive.getvalue()
        pull = {"number": 12, "user": USER, "merged_by": USER, "merged_at": merged.isoformat(),
                "head": {"ref": "ticket/9"}}
        responses = {
            f"git/commits/{MERGE}": {"parents": [{"sha": BASE}, {"sha": HEAD}], "tree": {"sha": TREE}},
            "actions/workflows/opentofu-preview.yml": {"id": 5, "path": approval.PREVIEW_WORKFLOW},
            "actions/runs/25": {
                "id": 25, "workflow_id": 5, "path": approval.PREVIEW_WORKFLOW, "event": "pull_request_target",
                "status": "completed", "conclusion": "success", "head_sha": HEAD, "head_branch": "ticket/9", "pull_requests": [],
                "run_attempt": 1, "repository": {"id": 321}, "head_repository": {"id": 321},
                "run_started_at": started.isoformat(), "updated_at": posted.isoformat(),
            },
            f"actions/runs/25/artifacts?name=preview-12-1-{self.stack_id}&per_page=100": [{"artifacts": [{
                "id": 45, "name": f"preview-12-1-{self.stack_id}", "expired": False, "created_at": started.isoformat(),
                "digest": "sha256:" + approval.sha256(archive), "expires_at": (now + timedelta(hours=20)).isoformat(),
            }]}],
        }
        environment = {"GITHUB_REPOSITORY": REPO, "GITHUB_REPOSITORY_ID": "321", "STACK_ID": self.stack_id, "GITHUB_SHA": MERGE,
                       "GITHUB_SERVER_URL": "https://github.com"}
        with patch.dict(os.environ, environment), \
             patch.object(approval, "datetime", wraps=datetime) as clock, \
             patch.object(approval, "merged_pull", return_value=(pull, BASE, HEAD, TREE)), \
             patch.object(approval, "existing_comment", return_value={"body": body, "updated_at": posted.isoformat()}), \
             patch_api(side_effect=lambda endpoint, *_: responses[endpoint.removeprefix(f"repos/{REPO}/")]), \
             patch.object(approval, "download", return_value=archive), \
             patch.object(approval, "eligible", return_value=True):
            clock.now.return_value = now
            # post_merge_plan.py fingerprints with this same post-merge registry entry.
            self.assertEqual(load_stacks()[self.stack_id]["state_identity"], self.entry["state_identity"])
            if policy in ("routine", "no-changes"):
                self.assertIn("merged their own PR", approval.verify_approval(digest, policy))
                if policy == "routine":
                    with self.assertRaisesRegex(approval.Hold, "fresh plan differs"):
                        approval.verify_approval(digest, "no-changes")
            else:
                # Without the exact opt-in line, the maintainer's own merge does not authorize it.
                lookup = approval.paginated
                no_opt_in = lambda endpoint, *args: [] if "/reviews?" in endpoint or "/comments?" in endpoint \
                    else lookup(endpoint, *args)
                with patch.object(approval, "paginated", side_effect=no_opt_in), \
                     self.assertRaisesRegex(approval.Hold, "explicitly authorizes"):
                    approval.verify_approval(digest, policy)
            with self.assertRaisesRegex(approval.Hold, "fresh plan differs"):
                approval.verify_approval("f" * 64, policy)


class WebsiteHostingAutoApplyTest(NewStackAutoApplyTest):
    """Registering the website hosting stack: the maintainer's merge authorizes its creates, not a token rotation."""

    stack_id, entry = WEBSITE_STACK, WEBSITE_ENTRY
    proposed = {WEBSITE_STACK: WEBSITE_ENTRY}

    def test_token_rotation_needs_the_delete_opt_in_after_the_merge(self):
        self.check_authorization("delete")


class PagesOffApprovalTest(PreviewHarness):
    """Turning off Pages on the website repository merges only with the preview's exact delete opt-in."""

    def test_maintainer_merge_needs_the_exact_delete_opt_in(self):
        digest = "e" * 64
        summary = "GitHub Pages: enabled → disabled, and the github-pages environment deleted."
        result = {"tree": TREE, "status": "changes", "fingerprint": digest, "summary": summary,
                  "delete": True, "repository_risk": False}
        self.write_artifact(result, f"preview-12-1-{REPOSITORIES_STACK}")
        published = self.run_script("publish", "artifacts")
        self.assertEqual(published.returncode, 0, published.stderr)
        body = self.published_body()
        evidence = json.loads(body.splitlines()[1][len("<!-- opentofu-evidence "):-len(" -->")])
        preview_id = evidence["stacks"][REPOSITORIES_STACK]["preview_id"]

        registered_stacks(self)
        now = datetime(2026, 12, 1, 20, tzinfo=timezone.utc)
        started, posted, commented, merged = (now - timedelta(minutes=minutes) for minutes in (180, 120, 90, 60))
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("preview.json", json.dumps({"stack_id": REPOSITORIES_STACK, **result}))
        archive = archive.getvalue()
        pull = {"number": 12, "user": USER, "merged_by": USER, "merged_at": merged.isoformat(),
                "head": {"ref": "ticket/20"}}
        comments = []
        responses = {
            f"git/commits/{MERGE}": {"parents": [{"sha": BASE}, {"sha": HEAD}], "tree": {"sha": TREE}},
            "actions/workflows/opentofu-preview.yml": {"id": 5, "path": approval.PREVIEW_WORKFLOW},
            "actions/runs/25": {
                "id": 25, "workflow_id": 5, "path": approval.PREVIEW_WORKFLOW, "event": "pull_request_target",
                "status": "completed", "conclusion": "success", "head_sha": HEAD, "head_branch": "ticket/20", "pull_requests": [],
                "run_attempt": 1, "repository": {"id": 321}, "head_repository": {"id": 321},
                "run_started_at": started.isoformat(), "updated_at": posted.isoformat(),
            },
            f"actions/runs/25/artifacts?name=preview-12-1-{REPOSITORIES_STACK}&per_page=100": [{"artifacts": [{
                "id": 45, "name": f"preview-12-1-{REPOSITORIES_STACK}", "expired": False,
                "created_at": started.isoformat(), "digest": "sha256:" + approval.sha256(archive),
                "expires_at": (now + timedelta(hours=20)).isoformat(),
            }]}],
            "pulls/12/reviews?per_page=100": [[]],
            "issues/12/comments?per_page=100": [comments],
        }

        def api(endpoint, *args):
            if endpoint == "graphql":
                comment = comments[0]
                return {"data": {"node": {"id": comment["node_id"], "body": comment["body"], "lastEditedAt": None}}}
            return responses[endpoint.removeprefix(f"repos/{REPO}/")]

        def comment(line):
            comments[:] = [{"user": USER, "body": line, "node_id": "comment",
                            "created_at": commented.isoformat(), "updated_at": commented.isoformat()}]

        environment = {"GITHUB_REPOSITORY": REPO, "GITHUB_REPOSITORY_ID": "321", "STACK_ID": REPOSITORIES_STACK,
                       "GITHUB_SHA": MERGE, "GITHUB_SERVER_URL": "https://github.com"}
        with patch.dict(os.environ, environment), \
             patch.object(approval, "datetime", wraps=datetime) as clock, \
             patch.object(approval, "merged_pull", return_value=(pull, BASE, HEAD, TREE)), \
             patch.object(approval, "existing_comment", return_value={"body": body, "updated_at": posted.isoformat()}), \
             patch_api(side_effect=api), \
             patch.object(approval, "download", return_value=archive), \
             patch.object(approval, "eligible", return_value=True):
            clock.now.return_value = now
            with self.assertRaisesRegex(approval.Hold, "explicitly authorizes these deletes"):
                approval.verify_approval(digest, "delete")
            comment(f"/opentofu-allow-repository-risk {REPOSITORIES_STACK} {preview_id}")
            with self.assertRaises(approval.Hold):
                approval.verify_approval(digest, "delete")
            comment(f"/opentofu-allow-delete {REPOSITORIES_STACK} {preview_id}")
            self.assertIn("authorizes the matching deletes", approval.verify_approval(digest, "delete"))
            # The same evidence cannot pass as a lower class.
            with self.assertRaises(approval.Hold):
                approval.verify_approval(digest, "routine")
