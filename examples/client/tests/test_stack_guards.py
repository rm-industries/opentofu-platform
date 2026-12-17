"""Stack settings the platform's policy relies on but can't see in a plan. Standard library only, Python 3.9.

The pull request validation's Stack guards job runs this. STACK_GUARDS_ROOT checks another checkout instead.
"""

import json
import os
from pathlib import Path
import re
import unittest

ROOT = Path(os.environ.get("STACK_GUARDS_ROOT") or Path(__file__).resolve().parents[1])
SUFFIXES = (".tf", ".tf.json", ".tofu", ".tofu.json")
COMMENT = re.compile(r"(?m)^\s*(#|//).*$")
SECRET = re.compile(
    r'^resource "(github_actions(?:_environment|_organization)?_secret)" "([^"]+)" \{(.*?)^\}', re.M | re.S)
ALLOWED_VALUE = re.compile(
    r"^(?:var\.cloudflare_account_id"
    r"|cloudflare_zero_trust_access_service_token\.[A-Za-z_][A-Za-z0-9_-]*\.(?:client_id|client_secret))$"
)
DEPLOY_SECRET = re.compile(r'\n\s*secret_name\s*=\s*"CLOUDFLARE_API_TOKEN"\s*\n')


def configuration(directory):
    """The OpenTofu files under a directory, comments removed, as {relative path: text}."""
    return {
        path.relative_to(ROOT).as_posix(): COMMENT.sub("", path.read_text())
        for path in sorted(directory.rglob("*"))
        if path.is_file() and path.name.endswith(SUFFIXES)
        and not {".git", ".terraform"} & set(path.relative_to(ROOT).parts)
    }


def secrets(text):
    return [(f"{kind}.{name}", body) for kind, name, body in SECRET.findall(text)]


def hosting_roots():
    registry = json.loads((ROOT / "opentofu-stacks.json").read_text())
    config = json.loads((ROOT / "opentofu-client.json").read_text())
    default = config.get("stack_defaults", {}).get("credential_profile")
    return [entry["root"] for entry in registry.values()
            if entry.get("credential_profile", default) == "website-hosting"]


class StackGuardsTest(unittest.TestCase):
    def test_no_stack_creates_a_cloudflare_token(self):
        # RM's control plane creates every Cloudflare token for this client, the website deploy token included.
        for path, text in configuration(ROOT).items():
            with self.subTest(path):
                self.assertNotIn("cloudflare_account_token", text)
                self.assertNotRegex(text, r'\b(resource|data|ephemeral) "cloudflare_api_token"')

    def test_no_secret_takes_a_plaintext_value_or_ignores_changes(self):
        # A plain value puts the secret in the plan and the Plan Environment. ignore_changes doesn't protect it
        # either: GitHub provider 6.13.0 re-sends the value in state after any out-of-band change. The only plain
        # values allowed are the Cloudflare account ID, which is a public ID, and the non-production site's Access
        # service token credentials, which this repository creates and only its state and GitHub ever hold.
        for path, text in configuration(ROOT).items():
            for address, body in secrets(text):
                with self.subTest(path=path, secret=address):
                    self.assertNotRegex(body, r"\n\s*plaintext_value\s*=")
                    self.assertNotIn("ignore_changes", body)
                    for value in re.findall(r"\n\s*value\s*=\s*(.*)", body):
                        self.assertRegex(value.strip(), ALLOWED_VALUE)

    def test_the_website_deploy_token_secret_is_sealed(self):
        # The plan never needs the deploy token: each environment's secret takes the token sealed with that
        # environment's public key, which only GitHub can decrypt.
        for root in hosting_roots():
            with self.subTest(stack=root):
                deploy = [(address, body) for text in configuration(ROOT / root).values()
                          for address, body in secrets(text) if DEPLOY_SECRET.search(body)]
                self.assertIn("github_actions_environment_secret.cloudflare_api_token",
                              [address for address, _ in deploy], "the stack must seal production's deploy token")
                for address, body in deploy:
                    with self.subTest(secret=address):
                        self.assertRegex(body, r"\n\s*value_encrypted\s*=")
                        self.assertRegex(body, r"\n\s*key_id\s*=")
                        self.assertNotRegex(body, r"\n\s*(value|plaintext_value)\s*=")


if __name__ == "__main__":
    unittest.main()
