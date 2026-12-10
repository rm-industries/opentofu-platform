#!/usr/bin/env python3
"""Resolve portable stack metadata and GitHub credential environments."""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re


# The client repository: OPENTOFU_CLIENT_ROOT, or the working directory. The workflows run the platform's code
# from its own checkout, so this is never the platform itself.
REPOSITORY = Path(os.environ.get("OPENTOFU_CLIENT_ROOT") or ".").resolve()


ID = r"[a-z0-9][a-z0-9-]*"


def load_profiles():
    return json.loads(Path(__file__).with_name("credential-profiles.json").read_text())


def stack_entry(name, entry, profiles, repository):
    """Validate one registry entry. Without a repository, the root is checked by syntax only."""
    identity = entry["state_identity"]
    root = PurePosixPath(entry["root"])
    profile = entry["credential_profile"]
    if not all(isinstance(value, str) for value in (name, identity, profile)) or profile not in profiles:
        raise ValueError("Invalid stack registry entry.")
    environments = profiles[profile]
    if (
        root.is_absolute() or root.parts[:1] != ("stacks",) or ".." in root.parts
        or not re.fullmatch(r"[a-z0-9][a-z0-9./_-]+", str(root))
        or (repository is not None and (
            not (repository / root).is_dir() or (repository / root).resolve() != repository / root
        ))
        or any(
            not re.fullmatch(ID, value)
            for value in (name, identity, profile, environments["plan_environment"], environments["apply_environment"])
        )
    ):
        raise ValueError("Invalid stack registry entry.")
    return {
        "id": name,
        "root": str(root),
        "state_identity": identity,
        "state_group": f"opentofu-state-{identity}",
        "credential_profile": profile,
        "plan_environment": environments["plan_environment"],
        "apply_environment": environments["apply_environment"],
    }


def load_stacks():
    registry = json.loads((REPOSITORY / "opentofu-stacks.json").read_text())
    profiles = load_profiles()
    return {name: stack_entry(name, entry, profiles, REPOSITORY) for name, entry in registry.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stack_id", nargs="?")
    args = parser.parse_args()
    stack_id = args.stack_id
    try:
        stacks = load_stacks()
    except (KeyError, OSError, TypeError, ValueError):
        parser.exit(1, "Invalid OpenTofu stack registry or GitHub credential profile.\n")
    if stack_id and stack_id not in stacks:
        parser.exit(1, "Unknown OpenTofu stack.\n")
    selected = stacks[stack_id] if stack_id else {}
    matrix = {"include": [selected] if selected else list(stacks.values())}
    # An empty registry selects no stacks. Workflows skip the matrix when the count is 0.
    outputs = {**selected, "matrix": json.dumps(matrix), "count": len(matrix["include"])}
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        for name, value in outputs.items():
            print(f"{name}={value}", file=output)


if __name__ == "__main__":
    main()
