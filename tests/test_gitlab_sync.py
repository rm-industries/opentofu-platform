"""Run the workflow's push against a disposable Git remote without network access."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from workflow_yaml import load


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/gitlab-sync.yml"


class GitLabSyncTests(unittest.TestCase):
    def test_sync_preserves_history_tags_and_remote_only_refs(self):
        step = load(WORKFLOW.read_text())["jobs"]["sync"]["steps"][-1]
        with tempfile.TemporaryDirectory() as directory:
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=directory, text=True).strip()

            git("init", "-q", "-b", "main")
            git("config", "user.name", "Example")
            git("config", "user.email", "test@example.com")
            git("config", "commit.gpgsign", "false")
            git("commit", "-qm", "first", "--allow-empty")
            git("tag", "release/v1")
            git("init", "-q", "--bare", "backup.git")
            git("push", "-q", "backup.git", "HEAD:refs/heads/keep")
            git("commit", "-qm", "second", "--allow-empty")
            url = "https://gitlab.com/example-org/example-site.git"
            git("config", f"url.{directory}/backup.git.insteadOf", url)
            subprocess.run(["bash", "-c", step["run"]], cwd=directory, check=True, env={
                **os.environ, "GITLAB_REPOSITORY_URL": url, "GITLAB_TOKEN": "fixture",
                "GIT_ALLOW_PROTOCOL": "file", "RUNNER_TEMP": directory,
            })
            self.assertEqual(git("--git-dir=backup.git", "rev-parse", "main"), git("rev-parse", "HEAD"))
            for ref in ("keep", "release/v1", "main^"):
                self.assertEqual(git("--git-dir=backup.git", "rev-parse", ref), git("rev-parse", "HEAD^"))
