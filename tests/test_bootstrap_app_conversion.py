from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest


ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "scripts/bootstrap/helper.py"
MANIFEST = str(ROOT / "tests/fixtures/client-manifest.json")
ORG = "example-org"
KEY_LABEL = "RSA " + "PRIVATE KEY"
PEM = f"-----BEGIN {KEY_LABEL}-----\nTUlJRXBBSUJBQUtDQVFFQXRlc3Q=\n-----END {KEY_LABEL}-----\n"
CLIENT_SECRET = "client-secret-value-0123456789"
WEBHOOK_SECRET = "webhook-secret-value-0123456789"

FAKE_OP = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_OP_LOG"], "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "stdin": sys.stdin.read()}) + "\\n")
print("created item with every field shown")
"""


def plan_permissions():
    result = subprocess.run(
        [sys.executable, str(HELPER), "manifest", "plan"], capture_output=True, text=True, check=True,
        env={**os.environ, "BOOTSTRAP_MANIFEST": MANIFEST},
    )
    return json.loads(result.stdout)["default_permissions"]


class ConversionServer:
    def __init__(self, body):
        self.requests = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                server.requests.append(self.path)
                payload = json.dumps(body).encode()
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def conversion(**overrides):
    body = {
        "id": 424242,
        "slug": "ex-opentofu-plan",
        "name": "EX OpenTofu Plan",
        "client_id": "Iv23liExample",
        "owner": {"login": ORG, "type": "Organization"},
        "permissions": plan_permissions(),
        "pem": PEM,
        "client_secret": CLIENT_SECRET,
        "webhook_secret": WEBHOOK_SECRET,
    }
    body.update(overrides)
    return body


class AppConversionTest(unittest.TestCase):
    def convert(self, body, redirect):
        server = ConversionServer(body)
        self.addCleanup(server.close)
        directory = tempfile.mkdtemp()
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", directory]))
        fake_op = Path(directory, "op")
        fake_op.write_text(FAKE_OP)
        fake_op.chmod(0o755)
        log = Path(directory, "op.log")
        log.touch()
        result = subprocess.run(
            [sys.executable, str(HELPER), "convert-app", "plan", "--state", "s7ate", "--vault-id", "vault123"],
            input=redirect,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "BOOTSTRAP_MANIFEST": MANIFEST,
                "PATH": f"{directory}:{os.environ['PATH']}",
                "GITHUB_API_URL": server.url,
                "FAKE_OP_LOG": str(log),
            },
        )
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        return result, calls, server.requests

    def assert_no_secret(self, *texts):
        for text in texts:
            for secret in ("RSA PRIVATE KEY", "TUlJRXBBSUJB", CLIENT_SECRET, WEBHOOK_SECRET, "c0de"):
                self.assertNotIn(secret, text)

    def test_stores_credentials_in_vault_and_prints_only_identifiers(self):
        result, calls, requests = self.convert(
            conversion(), f"https://github.com/{ORG}/infrastructure?code=c0de&state=s7ate\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ["424242", "ex-opentofu-plan"])
        self.assert_no_secret(result.stdout, result.stderr)
        self.assertEqual(requests, ["/app-manifests/c0de/conversions"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"][:4], ["item", "create", "--vault", "vault123"])
        self.assertNotIn(PEM, " ".join(calls[0]["argv"]))
        item = json.loads(calls[0]["stdin"])
        self.assertEqual(item["title"], "GitHub App - EX OpenTofu Plan")
        self.assertEqual(item["category"], "SECURE_NOTE")
        fields = {field["label"]: field for field in item["fields"]}
        self.assertEqual(fields["private_key"]["value"], PEM)
        self.assertEqual(fields["private_key"]["type"], "CONCEALED")
        self.assertEqual(fields["client_secret"]["type"], "CONCEALED")
        self.assertEqual(fields["webhook_secret"]["type"], "CONCEALED")
        self.assertEqual(fields["app_id"]["value"], "424242")

    def test_rejects_redirect_with_wrong_state_before_exchanging_code(self):
        result, calls, requests = self.convert(
            conversion(), f"https://github.com/{ORG}/infrastructure?code=c0de&state=forged\n"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((calls, requests), ([], []))
        self.assert_no_secret(result.stdout, result.stderr)

    def test_keeps_the_key_but_fails_when_app_is_not_org_owned(self):
        result, calls, _ = self.convert(
            conversion(owner={"login": "someone", "type": "User"}),
            f"https://github.com/{ORG}/infrastructure?code=c0de&state=s7ate",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("owned by", result.stderr)
        self.assert_no_secret(result.stdout, result.stderr)

    def test_keeps_the_key_but_fails_when_permissions_drift(self):
        drifted = {**plan_permissions(), "administration": "write"}
        result, calls, _ = self.convert(
            conversion(permissions=drifted),
            f"https://github.com/{ORG}/infrastructure?code=c0de&state=s7ate",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(calls), 1)
        self.assertIn("administration", result.stderr)


if __name__ == "__main__":
    unittest.main()
