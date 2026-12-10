"""This repository is public: no file names a client.

The forbidden values are stored as SHA-256 hashes of their normalized form, so the gate doesn't publish what it
guards. Normalizing lowercases a value and keeps only its letter and digit runs, joined by single spaces, so
`Example-Org`, `example.org` and `Example Org` are all `example org`. The gate hashes every run of up to
MAX_TOKENS consecutive tokens in each tracked file and in the commit messages, and fails on any match.

To forbid another value, add the output of `python3 tests/test_no_client_data.py --hash 'value'` to FORBIDDEN.
"""

import hashlib
from pathlib import Path
import re
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]

# The source consumer's names, domain and hosts, Cloudflare account and zone, GitHub App and installation IDs,
# organization ID, 1Password vault, state bucket, R2 endpoint, and the platform owner's GitLab namespace.
FORBIDDEN = {
    "daf70f972daac15141f1a82541018fee9c3cdf82865764b92f7bc37f6a87ac82": "consumer domain",
    "b2b2fe510f078222ff83f634288f92887367af6382bb6834699b5f75d63b909a": "consumer www host",
    "9b20609028160ce93e009c4764624252a099f3815064b7fed524675daf974fb6": "consumer domain label",
    "e5e263dac63c0eedd503a4f7be723b9498b23c05e92cfe9118554f955cbc1eaa": "consumer business name and organization",
    "2a0b6287a0e65cff2844cf0887b1c19d960385071c4a0da3d90cfea2c3824e3f": "consumer short name",
    "9484094022040293a3d78dcc41e5af054f1a488aa8f1c814938cbc3972965c0c": "consumer code",
    "48ad85cba7312a7e3e731da80f203b3984a12b70efe96793552c9128a1781b29": "Cloudflare account ID",
    "718472d3e936324ab1fe3d61386808803d4e2d4d27ed49725c9668094ae3fbdb": "Cloudflare zone ID",
    "53d8aa958a5c6c1a491ee2dee3f3642071b7b44e09e580e3d1d0015c12c59e0e": "GitHub App ID (plan)",
    "b2dbb7685bbfcd3c6c70090374d847be2247cb0b717d9b19b3540ba6b9cce3fd": "GitHub App ID (deploy)",
    "1234eb971c6529631c178b6931b21fce213b7145e0ed5b9f427fc74e3b8607a3": "GitHub App installation ID (plan)",
    "0f8cc3499b159b0f48ccc940481933e209a0f701d2aba083f815ea08982b9827": "GitHub App installation ID (deploy)",
    "9dc5422be51a1ef96a9bea455a6e77e2eb842ea1868aa95a63c2ef4cace85fc4": "1Password vault ID",
    "8d7884f23c97eaaed9910daf1d46df8ae6cc3e393321c4bc3108d3ae4b18fd03": "state bucket",
    "f5296a15d15d33be4b70aa75c4950816f97fc2cd8efe0d429cdd0308b7928e45": "R2 endpoint host",
    "4121250a72f04bb349d156b0eecd54caea3ffa56807d89cb4d2ae6872ef9a417": "GitHub organization ID",
    "79a69f8da581e7dce52240dbd951311a57fbfd90792d1b0cfe3ce07ffef9eaf3": "GitLab namespace ID",
}
# The most tokens in a forbidden value.
MAX_TOKENS = 6

# Addresses a fixture may use: the reserved example domains and the commit trailer's no-reply address.
ALLOWED_EMAIL = re.compile(r"[^@\s]+@(example\.(com|net|org)|anthropic\.com|users\.noreply\.github\.com)$")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")


def tokens(text):
    return re.findall(r"[a-z0-9]+", text.lower())


def digest(value):
    return hashlib.sha256(" ".join(tokens(value)).encode()).hexdigest()


def forbidden_in(text, forbidden):
    """The forbidden digests that some run of consecutive tokens in the text hashes to."""
    words = tokens(text)
    found = set()
    for start in range(len(words)):
        for end in range(start + 1, min(start + MAX_TOKENS, len(words)) + 1):
            hashed = hashlib.sha256(" ".join(words[start:end]).encode()).hexdigest()
            if hashed in forbidden:
                found.add(hashed)
    return found


def emails_in(text):
    return [match[0] for match in EMAIL.finditer(text) if not ALLOWED_EMAIL.match(match[0])]


def tracked_texts(messages=True):
    """Each tracked file's path and text, and optionally the commit messages, with its path as the name too."""
    files = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True).stdout
    for name in files.decode().split("\0"):
        path = ROOT / name
        if name and path.is_file():
            yield name, name + "\n" + path.read_bytes().decode("utf-8", "replace")
    if messages:
        log = subprocess.run(["git", "-C", str(ROOT), "log", "--format=%B%x00"], capture_output=True, check=True)
        yield "commit messages", log.stdout.decode("utf-8", "replace")


class NoClientDataTest(unittest.TestCase):
    def test_a_forbidden_value_is_found_in_any_spelling(self):
        forbidden = {digest("Example Client")}
        for text in ('name = "example-client"', "https://www.EXAMPLE.client/x", "Example_Client"):
            with self.subTest(text):
                self.assertEqual(forbidden_in(text, forbidden), {digest("Example Client")})
        for text in ("example clientele", "example-clients", "example"):
            with self.subTest(text):
                self.assertEqual(forbidden_in(text, forbidden), set())

    def test_a_real_email_address_is_found(self):
        # Built at run time so this file holds no address the gate rejects.
        address = "someone" + "@" + "client.co"
        self.assertEqual(emails_in(f"contact person@example.com or {address}."), [address])

    def test_no_tracked_file_or_commit_message_names_a_client(self):
        found = {}
        for name, text in tracked_texts():
            hits = forbidden_in(text, FORBIDDEN)
            if hits:
                found[name] = sorted(FORBIDDEN[hit] for hit in hits)
        self.assertEqual(found, {})

    def test_no_tracked_file_holds_a_real_email_address(self):
        found = {name: emails_in(text) for name, text in tracked_texts(messages=False)}
        self.assertEqual({name: hits for name, hits in found.items() if hits}, {})


if __name__ == "__main__":
    if sys.argv[1:2] == ["--hash"]:
        print(f'"{digest(sys.argv[2])}": "<what it is>",')
    else:
        unittest.main()
