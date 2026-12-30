"""Classify changes eligible for shared stack apply."""

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from stack_profiles import GITHUB_APPLY_BLOCK, HOSTING_APPLY_BLOCK, PROFILES, owns, profile_settings  # noqa: E402,F401

# The order in which a plan's policy escalates: a later policy's opt-in covers the earlier ones.
RANK = ("no-changes", "routine", "delete", "repository-risk")


def unique_resources(pairs):
    resources = dict(pairs)
    if len(resources) != len(pairs):
        raise ValueError("Duplicate resource key.")
    return resources


def permitted_token(side, roles):
    name = side.get("name")
    policies = side.get("policies")
    if not isinstance(name, str) or name not in roles or not isinstance(policies, list) or not policies:
        return False
    for statement in policies:
        if not isinstance(statement, dict) or statement.get("effect") != "allow":
            return False
        resources = statement.get("resources")
        if isinstance(resources, str):
            try:
                resources = json.loads(resources, object_pairs_hook=unique_resources)
            except (ValueError, RecursionError):
                return False
        groups = statement.get("permission_groups")
        if not isinstance(groups, list) or not groups:
            return False
        if not any(resources == grant["resources"] and all(group in grant["permission_groups"] for group in groups)
                   for grant in roles[name]):
            return False
    return True


def rollout_policy(plan, profile="cloudflare-zone"):
    from plan_rendering import sensitive_field
    from stacks import load_profiles
    from reviewed_plan import classify_change, has_material_drift, output_policy

    profiles = load_profiles()
    if (
        plan.get("errored") or plan.get("complete") is False or plan.get("deferred_changes")
        or has_material_drift(plan) or profile not in profiles
    ):
        return "blocked"
    rules = profiles[profile].get("policy", {})
    settings = profile_settings(profile)
    policy = output_policy(plan, settings.risk_policy)
    if policy == "blocked":
        return policy
    for resource in plan.get("resource_changes", []):
        change = resource["change"]
        if resource.get("previous_address") or resource.get("deposed") or change.get("importing"):
            return "blocked"
        kind = resource.get("type")
        address = resource.get("address")
        if ("allowed_types" in rules and kind not in rules["allowed_types"]
                or "allowed_addresses" in rules and address not in rules["allowed_addresses"]):
            return "blocked"
        if ("delete" in change["actions"] and address in rules.get("prevent_destroy", [])
                or "create" in change["actions"] and address in rules.get("prevent_create", [])):
            return "blocked"
        before, after = change.get("before"), change.get("after")
        roles = rules.get("token_roles", {}).get(kind)
        if roles and (
            any(sensitive_field(change.get("after_unknown", {}), field) for field in ("name", "policies"))
            or any(not permitted_token(side, roles) for side in (before, after) if side is not None)
        ):
            return "blocked"
        if change["actions"] == ["no-op"]:
            continue
        if not owns(profile, plan, resource):
            return "blocked"
        impact = classify_change(plan, resource, profile)
        if impact == "blocked":
            return "blocked"
        scope = rules.get("scope", {}).get(kind, {})
        permissions = rules.get("permissions", {}).get(kind, {})
        elevated = rules.get("elevated", {}).get(kind, [])
        if any(sensitive_field(change.get("after_unknown", {}), field)
               for field in set(scope).union(permissions, elevated)):
            return "blocked"
        for side in (before, after):
            if side is None:
                continue
            for field, allowed in scope.items():
                if side.get(field) not in allowed:
                    return "blocked"
            for field, allowed in permissions.items():
                values = side.get(field)
                if not isinstance(values, list) or any(value not in allowed for value in values):
                    return "blocked"
        if any((before or {}).get(field) != (after or {}).get(field)
               for field in elevated):
            ranked = "repository-risk"
        elif impact == "risk":
            ranked = (settings.resource_risk_policy or (lambda _: settings.risk_policy))(resource)
        else:
            ranked = "routine"
        policy = max(policy, ranked, key=RANK.index)
    return policy if policy == "no-changes" or plan.get("applyable", True) is True else "blocked"
