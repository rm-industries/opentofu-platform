#!/usr/bin/env python3
"""Compare private OpenTofu plans without exposing any of their values."""

from decimal import Decimal
import hmac
import json
from pathlib import Path

from plan_rendering import PreviewError, concealed


ACTIONS = {("no-op",), ("create",), ("update",), ("delete",), ("delete", "create"), ("create", "delete")}

def read_plan(filename):
    plan = json.loads(Path(filename).read_text(), parse_float=Decimal)
    if (
        plan.get("format_version") != "1.2"
        or plan.get("errored") is not False
        or plan.get("complete", True) is not True
        or plan.get("deferred_changes")
    ):
        raise PreviewError("The OpenTofu plan format is unsupported or the plan is incomplete.")
    schema = Path(filename).with_name("provider-schema.json")
    if schema.is_file():
        plan["_provider_schemas"] = json.loads(schema.read_text())["provider_schemas"]
    return plan


def canonical(value):
    # Preserve arbitrary-precision numbers and array order, and sort object keys.
    if isinstance(value, Decimal):
        if not value:
            return "0"
        sign, digits, exponent = value.as_tuple()
        digits = "".join(map(str, digits))
        significant = digits.rstrip("0")
        return ("-" if sign else "") + significant + "e" + str(exponent + len(digits) - len(significant))
    if type(value) is int:
        return canonical(Decimal(value))
    if isinstance(value, list):
        return "[" + ",".join(map(canonical, value)) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(
            json.dumps(name) + ":" + canonical(value[name]) for name in sorted(value)
        ) + "}"
    return json.dumps(value, allow_nan=False)


def fingerprint(filename, state_identity, key, profile=None):
    """The plan's keyed comparison digest. Only the stack's profile can excuse an unknown value."""
    from reviewed_plan import change_unknowns, has_material_drift, output_policy

    if not key:
        raise PreviewError("The plan comparison key is missing.")
    plan = read_plan(filename)
    if (
        set(plan) - {
            "format_version", "terraform_version", "timestamp", "errored", "complete", "applyable",
            "configuration", "variables", "planned_values", "prior_state", "resource_changes",
            "resource_drift", "output_changes", "checks", "deferred_changes", "relevant_attributes", "_provider_schemas",
        }
        or any(
            check.get("status") != "pass"
            or any(instance.get("status") != "pass" for instance in check.get("instances", []))
            for check in plan.get("checks") or []
        )
        or has_material_drift(plan)
    ):
        raise PreviewError("The plan contains unsupported state, output, or check changes.")

    changes = {}
    for resource in plan.get("resource_changes", []):
        change = resource["change"]
        actions = tuple(change["actions"])
        if (
            actions not in ACTIONS or resource.get("previous_address")
            or resource.get("deposed") or change.get("importing")
        ):
            raise PreviewError("The plan contains unsupported resource changes.")
        if actions == ("no-op",):
            continue
        address = resource["address"]
        if resource["mode"] != "managed" or address in changes:
            raise PreviewError("The plan contains unsupported resource identities.")
        unknown = change_unknowns(plan, resource, profile)
        if concealed(unknown):
            raise PreviewError("The plan has unknown material values.")
        changes[address] = resource

    if output_policy(plan, "delete") == "blocked":
        raise PreviewError("The plan has unsupported output actions or unknown output values.")
    outputs = {
        name: change for name, change in plan.get("output_changes", {}).items()
        if change["actions"] != ["no-op"]
    }
    payload = canonical(["opentofu-preview-fingerprint-v2", state_identity, plan["terraform_version"], changes, outputs])
    return hmac.digest(key.encode(), payload.encode(), "sha256").hex()
