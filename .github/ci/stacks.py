#!/usr/bin/env python3
"""Resolve portable stack metadata and GitHub credential environments."""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from stack_profiles import client_config_path, client_root  # noqa: E402


ID = r"[a-z0-9][a-z0-9-]*"


class RegistrationError(ValueError):
    pass


def provider_variable(name):
    # Restrict names to credential-shaped inputs. Never let a mapping control
    # shell startup, OpenTofu execution, workflow commands or state access.
    return (isinstance(name, str)
            and not name.startswith(("AWS_", "R2_", "B2_", "OP_", "GITHUB_", "GH_", "TF_", "TOFU_",
                                     "LD_", "DYLD_", "PYTHON", "BASH", "RUNNER_", "ACTIONS_", "GIT_"))
            and re.fullmatch(r"[A-Z][A-Z0-9_]*_(TOKEN|KEY|SECRET|PASSWORD|ID|PEM|PASSPHRASE)", name)
            and name not in {"STACK_ID", "PLAN_RUN_ID", "PLAN_ARTIFACT_ID"})


def load_profiles():
    profiles = json.loads(Path(__file__).with_name("credential-profiles.json").read_text())
    try:
        config = json.loads(client_config_path().read_text())
    except FileNotFoundError:
        return profiles
    custom = config.get("credential_profiles", {}) if isinstance(config, dict) else None
    if not isinstance(custom, dict):
        raise RegistrationError("Expected a credential_profiles object.")
    for name, settings in custom.items():
        if (name in profiles or not re.fullmatch(ID, name) or not isinstance(settings, dict)
                or set(settings) != {"plan_environment", "apply_environment", "variables"}
                or not all(isinstance(settings[key], str) and re.fullmatch(ID, settings[key])
                           for key in ("plan_environment", "apply_environment"))
                or not isinstance(settings["variables"], dict)):
            raise RegistrationError("Invalid credential profile or built-in override.")
        for destination, source in settings["variables"].items():
            if not provider_variable(source) or not (
                provider_variable(destination)
                or (re.fullmatch(r"TF_VAR_[a-zA-Z_][a-zA-Z0-9_]*", destination)
                    and destination != "TF_VAR_shared_state_passphrase")
            ):
                raise RegistrationError("Invalid provider credential variable.")
        profiles[name] = settings
    if ({p["plan_environment"] for p in profiles.values()}
            & {p["apply_environment"] for p in profiles.values()}):
        raise RegistrationError("Keep plan and apply environments separate.")
    return profiles


def default_profile(profiles):
    try:
        config = json.loads(client_config_path().read_text())
    except FileNotFoundError:
        return None
    if not isinstance(config, dict):
        raise ValueError("Expected an OpenTofu client configuration object.")
    if "stack_defaults" not in config:
        return None
    defaults = config["stack_defaults"]
    if not (isinstance(defaults, dict) and set(defaults) == {"credential_profile"}
            and isinstance(defaults["credential_profile"], str) and defaults["credential_profile"] in profiles):
        raise RegistrationError("Set stack_defaults.credential_profile to a known profile.")
    return defaults["credential_profile"]


def stack_entry(name, entry, profiles, repository, default=None):
    """Validate one registry entry. Without a repository, the root is checked by syntax only."""
    identity = entry["state_identity"]
    root = PurePosixPath(entry["root"])
    profile = entry.get("credential_profile", default)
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


def validate_bindings(stacks):
    for field in ("root", "state_identity"):
        seen = {}
        for name, stack in stacks.items():
            value = stack[field]
            if value in seen:
                raise RegistrationError(f"{name} and {seen[value]} share a {field}. Choose a unique {field}.")
            seen[value] = name


def load_stacks():
    repository = client_root()
    registry = json.loads((repository / "opentofu-stacks.json").read_text())
    profiles = load_profiles()
    default = default_profile(profiles)
    stacks = {name: stack_entry(name, entry, profiles, repository, default) for name, entry in registry.items()}
    if default:
        validate_bindings(stacks)
    return stacks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stack_id", nargs="?")
    args = parser.parse_args()
    stack_id = args.stack_id
    try:
        stacks = load_stacks()
    except RegistrationError as error:
        parser.exit(1, f"{error}\n")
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
