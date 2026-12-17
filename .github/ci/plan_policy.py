"""Classify changes eligible for shared stack apply."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from stack_profiles import GITHUB_APPLY_BLOCK, HOSTING_APPLY_BLOCK, PROFILES, owns, profile_settings  # noqa: E402,F401

# The order in which a plan's policy escalates: a later policy's opt-in covers the earlier ones.
RANK = ("no-changes", "routine", "delete", "repository-risk")


def rollout_policy(plan, profile="cloudflare-zone"):
    from stacks import load_profiles
    from reviewed_plan import classify_change, has_material_drift, output_policy

    if (
        plan.get("errored") or plan.get("complete") is False or plan.get("deferred_changes")
        or has_material_drift(plan) or (profile not in PROFILES and profile not in load_profiles())
    ):
        return "blocked"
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
        if impact == "risk":
            ranked = (settings.resource_risk_policy or (lambda _: settings.risk_policy))(resource)
        else:
            ranked = "routine"
        policy = max(policy, ranked, key=RANK.index)
    return policy if policy == "no-changes" or plan.get("applyable", True) is True else "blocked"
