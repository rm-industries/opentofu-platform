"""This repository is public: no file names a client.

The forbidden values are never stored in this repository, not even hashed: a hash of a short name or ID is recovered
by brute force in seconds. They come from the CLIENT_DATA_DENYLIST environment variable, one value per line, which
CI fills from the repository secret of the same name. In CI a missing list fails the gate; locally it is skipped.

Normalizing lowercases a value and keeps only its letter and digit runs, joined by single spaces, so
`Example-Org`, `example.org` and `Example Org` are all `example org`. The gate hashes every run of up to
MAX_TOKENS consecutive tokens in each tracked file and in the commit messages, and fails on any match.

To forbid another value, add it to the CLIENT_DATA_DENYLIST repository secret.
"""

import hashlib
import os
from pathlib import Path
import re
import subprocess
import unittest
import unittest.mock


ROOT = Path(__file__).resolve().parents[1]

# The forbidden values, as digests. Never commit them, even hashed: CI reads them from a secret.
FORBIDDEN_ENV = "CLIENT_DATA_DENYLIST"
# The most tokens in a forbidden value.
MAX_TOKENS = 6

# Addresses a fixture may use: the reserved example domains and the commit trailer's no-reply address.
ALLOWED_EMAIL = re.compile(r"[^@\s]+@(example\.(com|net|org)|anthropic\.com|users\.noreply\.github\.com)$")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")


def tokens(text):
    return re.findall(r"[a-z0-9]+", text.lower())


def digest(value):
    return hashlib.sha256(" ".join(tokens(value)).encode()).hexdigest()


def forbidden_values():
    """The listed values by digest, from CLIENT_DATA_DENYLIST, one per line."""
    lines = os.environ.get(FORBIDDEN_ENV, "").splitlines()
    return {digest(line): line for line in lines if tokens(line)}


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
        forbidden = forbidden_values()
        if not forbidden:
            if os.environ.get("GITHUB_ACTIONS") == "true":
                self.fail(f"The {FORBIDDEN_ENV} secret is missing, so the client-data gate can't run.")
            self.skipTest(f"Set {FORBIDDEN_ENV} to run the client-data gate locally.")
        found = {}
        for name, text in tracked_texts():
            hits = forbidden_in(text, forbidden)
            if hits:
                # Report where, never what: CI logs are public.
                found[name] = len(hits)
        self.assertEqual(found, {})

    def test_the_gate_fails_in_ci_without_its_list_and_reads_one_value_per_line(self):
        with unittest.mock.patch.dict(os.environ, {FORBIDDEN_ENV: "Example Client\n\n  \nexample-org.example"}):
            self.assertEqual(set(forbidden_values()), {digest("Example Client"), digest("example-org.example")})
        with unittest.mock.patch.dict(os.environ, {FORBIDDEN_ENV: ""}):
            self.assertEqual(forbidden_values(), {})

    def test_no_tracked_file_holds_a_real_email_address(self):
        found = {name: emails_in(text) for name, text in tracked_texts(messages=False)}
        self.assertEqual({name: hits for name, hits in found.items() if hits}, {})


if __name__ == "__main__":
    unittest.main()
