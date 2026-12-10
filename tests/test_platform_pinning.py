"""The platform's scripts come from the commit the reusable workflow was called at.

Each reusable workflow has one `platform` job. It reads the job_workflow_ref and job_workflow_sha claims from the
job's OIDC token, and every other job checks out the platform at exactly that repository and commit before it runs
platform code. A client pinning a tag therefore runs that tag's scripts, never the default branch's.
"""

import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlparse

from workflow_yaml import load


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
REUSABLE = sorted(path.name for path in WORKFLOWS.glob("opentofu-*.yml"))
PLATFORM_DIR = ".opentofu-platform"
CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
PINNED_CHECKOUT = {
    "repository": "${{ needs.platform.outputs.repository }}",
    "ref": "${{ needs.platform.outputs.sha }}",
    "path": PLATFORM_DIR,
    "persist-credentials": False,
}
SHA = "0123456789abcdef0123456789abcdef01234567"
TAG_REF = "rm-industries/opentofu-platform/.github/workflows/opentofu-plan.yml@refs/tags/v0.1.0"


def workflow(name):
    return load((WORKFLOWS / name).read_text())


def needs(job):
    value = job.get("needs", [])
    return [value] if isinstance(value, str) else value


def platform_job_text(name):
    """The `platform` job exactly as written, from its key to the next job or comment at the same indentation."""
    lines = (WORKFLOWS / name).read_text().splitlines(keepends=True)
    start = lines.index("  platform:\n")
    end = next((index for index in range(start + 1, len(lines)) if re.match(r"  \S", lines[index])), len(lines))
    return "".join(lines[start:end]).rstrip("\n")


def jwt(claims):
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    return f"{part({'alg': 'RS256'})}.{part(claims)}.signature"


class PlatformJobShapeTest(unittest.TestCase):
    def test_every_reusable_workflow_is_called_and_resolves_the_same_way(self):
        self.assertEqual(len(REUSABLE), 7)
        first = workflow(REUSABLE[0])["jobs"]["platform"]
        for name in REUSABLE:
            with self.subTest(name):
                document = workflow(name)
                self.assertEqual(list(document["on"]), ["workflow_call"])
                self.assertEqual(document["permissions"], {})
                self.assertEqual(document["jobs"]["platform"], first)

    def test_the_platform_job_is_byte_identical_in_every_reusable_workflow(self):
        # Parsing could hide a difference the loader ignores, such as a comment or quoting in the resolver.
        first = platform_job_text(REUSABLE[0])
        self.assertIn("job_workflow_sha", first)
        for name in REUSABLE[1:]:
            with self.subTest(name):
                self.assertEqual(platform_job_text(name), first)

    def test_the_platform_job_holds_only_an_oidc_token_and_runs_no_client_code(self):
        job = workflow(REUSABLE[0])["jobs"]["platform"]
        self.assertEqual(job["permissions"], {"id-token": "write"})
        self.assertEqual(job["if"], "github.ref == 'refs/heads/main'")
        self.assertNotIn("environment", job)
        self.assertEqual([step.get("shell") for step in job["steps"]], ["python3 {0}"])
        self.assertNotIn("uses", job["steps"][0])

    def test_every_job_running_platform_code_checks_out_the_called_commit_first(self):
        checked = 0
        for name in REUSABLE:
            for job_name, job in workflow(name)["jobs"].items():
                if job_name == "platform" or "steps" not in job:
                    continue
                with self.subTest(workflow=name, job=job_name):
                    steps = job["steps"]
                    if all("uses" not in step for step in steps):
                        # A job with no checkout, such as the fork notice, runs no repository code at all.
                        for step in steps:
                            self.assertNotRegex(step["run"], r"\.opentofu-platform|\.github/ci|scripts/")
                        continue
                    platform_checkouts = [index for index, step in enumerate(steps)
                                          if step.get("with", {}).get("path") == PLATFORM_DIR]
                    self.assertEqual(len(platform_checkouts), 1)
                    checkout = steps[platform_checkouts[0]]
                    self.assertTrue(checkout["uses"].startswith(CHECKOUT))
                    self.assertEqual(checkout["with"], PINNED_CHECKOUT)
                    self.assertIn("platform", needs(job))
                    for index, step in enumerate(steps):
                        run = step.get("run", "")
                        # Platform code always runs from the pinned checkout, never from the client's tree.
                        self.assertNotRegex(run, r"(?<!\.opentofu-platform/)(?<![\w-])(\.github/ci|scripts)/")
                        if PLATFORM_DIR in run:
                            self.assertGreater(index, platform_checkouts[0])
                    checked += 1
        self.assertGreaterEqual(checked, 11)

    def test_nested_calls_resolve_to_the_platforms_own_reusable_workflows(self):
        # In a called workflow, `./` names the platform at the called commit, so only local paths stay pinned.
        called = set()
        for name in REUSABLE:
            for job_name, job in workflow(name)["jobs"].items():
                if "uses" in job:
                    with self.subTest(workflow=name, job=job_name):
                        match = re.fullmatch(r"\./\.github/workflows/([a-z-]+\.yml)", job["uses"])
                        self.assertIsNotNone(match, job["uses"])
                        self.assertIn(match[1], REUSABLE)
                        self.assertEqual(list(workflow(match[1])["on"]), ["workflow_call"])
                        called.add((name, match[1]))
        self.assertEqual(called, {
            ("opentofu-apply.yml", "opentofu-apply-stack.yml"),
            ("opentofu-plan.yml", "opentofu-plan-stack.yml"),
            ("opentofu-plan-stack.yml", "opentofu-apply-stack.yml"),
            ("opentofu-preview.yml", "opentofu-preview-pr.yml"),
        })

    def test_nested_calls_grant_the_token_the_called_platform_job_needs(self):
        for name in REUSABLE:
            for job_name, job in workflow(name)["jobs"].items():
                if "uses" in job:
                    with self.subTest(workflow=name, job=job_name):
                        self.assertTrue(job["uses"].startswith("./.github/workflows/opentofu-"))
                        self.assertEqual(job["permissions"].get("id-token"), "write")


class TokenServer(BaseHTTPRequestHandler):
    claims = {}
    requests = []

    def do_GET(self):
        query = parse_qs(urlparse(self.path).query)
        TokenServer.requests.append((self.headers.get("Authorization"), query.get("audience")))
        body = json.dumps({"value": jwt(TokenServer.claims)}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class PlatformResolutionTest(unittest.TestCase):
    """Runs the platform job's resolver against a stand-in OIDC endpoint."""

    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), TokenServer)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def resolve(self, claims, token_url=True):
        TokenServer.claims, TokenServer.requests = claims, []
        step = workflow(REUSABLE[0])["jobs"]["platform"]["steps"][0]
        with tempfile.TemporaryDirectory() as directory:
            script, output = Path(directory, "resolve.py"), Path(directory, "output")
            script.write_text(step["run"])
            env = {key: value for key, value in os.environ.items() if not key.startswith("ACTIONS_ID_TOKEN")}
            env["GITHUB_OUTPUT"] = str(output)
            if token_url:
                env["ACTIONS_ID_TOKEN_REQUEST_URL"] = f"http://127.0.0.1:{self.server.server_port}/token?api-version=2.0"
                env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = "request-bearer"
            # The step's shell is `python3 {0}`.
            result = subprocess.run(step["shell"].replace("{0}", str(script)).split(), capture_output=True,
                                    text=True, env=env)
            outputs = dict(line.split("=", 1) for line in output.read_text().splitlines()) if output.exists() else {}
        return result, outputs

    def test_a_tag_call_resolves_to_the_platform_repository_and_the_called_commit(self):
        result, outputs = self.resolve({"job_workflow_ref": TAG_REF, "job_workflow_sha": SHA,
                                        "workflow_sha": "f" * 40, "repository": "example-org/infrastructure"})
        self.assertEqual(result.returncode, 0, result.stderr)
        # The called workflow's commit, never the caller's workflow_sha.
        self.assertEqual(outputs, {"repository": "rm-industries/opentofu-platform", "sha": SHA})
        self.assertEqual(TokenServer.requests, [("bearer request-bearer", ["opentofu-platform"])])
        self.assertIn("refs/tags/v0.1.0", result.stdout)
        self.assertNotIn(jwt(TokenServer.claims), result.stdout + result.stderr)

    def test_branch_and_commit_calls_resolve_too(self):
        for ref in ("refs/heads/main", SHA):
            with self.subTest(ref):
                claims = {"job_workflow_ref": TAG_REF.replace("refs/tags/v0.1.0", ref), "job_workflow_sha": SHA}
                result, outputs = self.resolve(claims)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(outputs["sha"], SHA)

    def test_a_token_without_the_called_workflow_and_commit_fails_without_outputs(self):
        for claims in (
            {"job_workflow_ref": TAG_REF},
            {"job_workflow_ref": TAG_REF, "job_workflow_sha": "v0.1.0"},
            {"job_workflow_ref": TAG_REF, "job_workflow_sha": SHA.upper()},
            {"job_workflow_sha": SHA},
            {"job_workflow_ref": "rm-industries/opentofu-platform@refs/tags/v0.1.0", "job_workflow_sha": SHA},
            {"job_workflow_ref": TAG_REF + "\nsha=" + "e" * 40, "job_workflow_sha": SHA},
        ):
            with self.subTest(claims):
                result, outputs = self.resolve(claims)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(outputs, {})
                self.assertIn("does not name the called platform workflow", result.stderr)

    def test_a_caller_that_withholds_the_token_is_told_to_grant_it(self):
        result, outputs = self.resolve({}, token_url=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(outputs, {})
        self.assertIn("id-token: write", result.stderr)


if __name__ == "__main__":
    unittest.main()
