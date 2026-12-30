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
    if "github_repository_variables" in config:
        variables = config["github_repository_variables"]
        reserved = {"TF_VAR_github_app_id", "TF_VAR_github_app_installation_id", "TF_VAR_github_app_private_key",
                    "TF_VAR_shared_state_passphrase", "TF_VAR_state_passphrase", "TF_VAR_billing_email",
                    "TF_VAR_cloudflare_zone_id", "TF_VAR_cloudflare_account_id"}
        if not isinstance(variables, dict) or not variables or any(
            (destination != "GITLAB_TOKEN" and not re.fullmatch(r"TF_VAR_[a-zA-Z_][a-zA-Z0-9_]*", destination))
            or destination in reserved
            or not provider_variable(source) or source == "CLOUDFLARE_API_TOKEN"
            for destination, source in variables.items()
        ):
            raise RegistrationError("Invalid GitHub repository credential binding.")
        profiles["github-repositories"]["repository_variables"] = variables
    for name, settings in custom.items():
        if (name in profiles or not re.fullmatch(ID, name) or not isinstance(settings, dict)
                or set(settings) - {"inputs", "state_passphrase_alias", "allowed_stacks"} != {"plan_environment", "apply_environment", "variables"}
                or not all(isinstance(settings[key], str) and re.fullmatch(ID, settings[key])
                           for key in ("plan_environment", "apply_environment"))
                or ("state_passphrase_alias" in settings and settings["state_passphrase_alias"] != "TF_VAR_state_passphrase")
                or not isinstance(settings["variables"], dict)):
            raise RegistrationError("Invalid credential profile or built-in override.")
        for destination, source in settings["variables"].items():
            if not provider_variable(source) or not (
                provider_variable(destination)
                or (re.fullmatch(r"TF_VAR_[a-zA-Z_][a-zA-Z0-9_]*", destination)
                    and destination not in {"TF_VAR_shared_state_passphrase", "TF_VAR_state_passphrase"})
            ):
                raise RegistrationError("Invalid provider credential variable.")
        inputs = settings.get("inputs", [])
        if not isinstance(inputs, list) or any(
            key not in ("TF_VAR_cloudflare_zone_id", "TF_VAR_cloudflare_account_id")
            or key in settings["variables"] for key in inputs
        ):
            raise RegistrationError("Invalid or conflicting trusted profile input.")
        profiles[name] = settings
        if "allowed_stacks" in settings:
            allowed = settings["allowed_stacks"]
            if not isinstance(allowed, dict) or not allowed:
                raise RegistrationError("Expected a nonempty allowed_stacks object.")
            for stack, binding in allowed.items():
                if (not isinstance(binding, dict) or set(binding) != {"root", "state_identity"}
                        or not isinstance(binding["root"], str)):
                    raise RegistrationError("Invalid allowed stack binding.")
                stack_entry(stack, binding, profiles, None, name)
    if "github_repository_stack" in config:
        name = config["github_repository_stack"]
        if (not isinstance(name, str) or name == "github-organization"
                or "github_repository_variables" not in config):
            raise RegistrationError("Invalid GitHub repository stack.")
        registered = load_stacks(profiles)
        validate_bindings(registered)
        selected = registered.get(name)
        if not selected or selected["credential_profile"] != "github-repositories":
            raise RegistrationError("Invalid GitHub repository stack.")
        profiles["github-repositories"]["repository_stack"] = selected
    if ({p["plan_environment"] for p in profiles.values()}
            & {p["apply_environment"] for p in profiles.values()}):
        raise RegistrationError("Keep plan and apply environments separate.")
    presets = config.get("policy_presets", {})
    bindings = config.get("profile_policies", {})
    if not isinstance(presets, dict) or not isinstance(bindings, dict):
        raise RegistrationError("Expected policy preset and profile binding objects.")
    for name, rules in presets.items():
        if name in profiles or not re.fullmatch(ID, name) or not isinstance(rules, dict) or not rules:
            raise RegistrationError("Invalid or reserved policy preset.")
        validate_rules(rules)
    for profile, preset in bindings.items():
        if profile not in profiles or not isinstance(preset, str) or preset not in presets:
            raise RegistrationError("Unknown policy preset or profile.")
        profiles[profile]["policy"] = presets[preset]
    return profiles


def valid_scope_map(value):
    return isinstance(value, dict) and bool(value) and all(
        key.strip() and (valid_scope_map(item) if isinstance(item, dict)
                         else isinstance(item, str) and item.strip())
        for key, item in value.items()
    )


def valid_grant(grant):
    if not isinstance(grant, dict) or set(grant) != {"resources", "permission_groups"}:
        return False
    groups = grant["permission_groups"]
    return valid_scope_map(grant["resources"]) and isinstance(groups, list) and bool(groups) and all(
        valid_scope_map(group) and isinstance(group.get("id"), str)
        for group in groups
    )


def validate_rules(rules):
    for rule, resources in rules.items():
        if rule in {"allowed_types", "allowed_addresses", "prevent_destroy", "prevent_create"}:
            if not isinstance(resources, list) or not resources or not all(
                isinstance(value, str) and value and value == value.strip() and
                (rule != "allowed_types" or re.fullmatch(r"[a-z][a-z0-9_]*", value))
                for value in resources
            ):
                raise RegistrationError("Invalid policy resource list.")
            continue
        if rule not in {"scope", "permissions", "elevated", "token_roles"} or not isinstance(resources, dict) or not resources:
            raise RegistrationError("Invalid policy rule.")
        for kind, fields in resources.items():
            if not re.fullmatch(r"[a-z][a-z0-9_]*", kind):
                raise RegistrationError("Invalid policy resource.")
            if rule == "elevated":
                if not isinstance(fields, list) or not fields or not all(
                    isinstance(f, str) and re.fullmatch(r"[a-z][a-z0-9_]*", f) for f in fields
                ):
                    raise RegistrationError("Invalid elevated attributes.")
                continue
            if not isinstance(fields, dict) or not fields:
                raise RegistrationError("Invalid policy resource.")
            for field, allowed in fields.items():
                if rule == "token_roles":
                    if (not field.strip() or not isinstance(allowed, list) or not allowed
                            or not all(valid_grant(grant) for grant in allowed)):
                        raise RegistrationError("Invalid token role.")
                    continue
                if (not re.fullmatch(r"[a-z][a-z0-9_]*", field) or not isinstance(allowed, list)
                        or not allowed or not all(
                            (rule == "scope" and v is None) or (isinstance(v, str) and v.strip())
                            for v in allowed
                        )):
                    raise RegistrationError("Invalid policy attribute or allowed values.")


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
    if "allowed_stacks" in environments:
        binding = environments["allowed_stacks"].get(name)
        if entry["root"] != str(root) or binding != {"root": str(root), "state_identity": identity}:
            raise RegistrationError("Invalid OpenTofu stack registry binding for credential profile.")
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


def load_stacks(profiles=None):
    repository = client_root()
    registry = json.loads((repository / "opentofu-stacks.json").read_text())
    if profiles is None:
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
        profiles = load_profiles()
        stacks = load_stacks(profiles)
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
    if selected:
        inputs = profiles[selected["credential_profile"]].get("inputs", [])
        outputs["profile_inputs"] = " ".join(inputs)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        for name, value in outputs.items():
            print(f"{name}={value}", file=output)


if __name__ == "__main__":
    main()
