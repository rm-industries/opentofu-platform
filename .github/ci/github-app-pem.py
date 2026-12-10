"""Restore PEM line wrapping after 1Password Environment transport."""

import base64
import binascii
import os
import re
import sys
import textwrap


def normalize(value):
    match = re.fullmatch(
        r"\s*-----BEGIN (RSA PRIVATE KEY|PRIVATE KEY)-----(.*?)-----END \1-----\s*",
        value,
        re.DOTALL,
    )
    if not match:
        raise ValueError
    label, body = match.groups()
    body = "".join(body.split())
    if not body or not base64.b64decode(body, validate=True):
        raise ValueError
    wrapped = "\n".join(textwrap.wrap(body, 64))
    return f"-----BEGIN {label}-----\n{wrapped}\n-----END {label}-----"


if __name__ == "__main__":
    try:
        print(normalize(os.environ[sys.argv[1]]))
    except (KeyError, ValueError, binascii.Error):
        sys.exit("The GitHub App private key is missing or invalid.")
