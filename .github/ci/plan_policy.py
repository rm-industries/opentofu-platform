"""Classify changes eligible for shared stack apply."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from stack_profiles import GITHUB_APPLY_BLOCK, HOSTING_APPLY_BLOCK, PROFILES, owns, profile_settings  # noqa: E402,F401

# The order in which a plan's policy escalates: a later policy's opt-in covers the earlier ones.
RANK = ("no-changes", "routine", "delete", "repository-risk")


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
        if change["actions"] == ["no-op"]:
            continue
        if not owns(profile, plan, resource):
            return "blocked"
        impact = classify_change(plan, resource, profile)
        if impact == "blocked":
            return "blocked"
        kind = resource.get("type")
        before, after = change.get("before"), change.get("after")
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
