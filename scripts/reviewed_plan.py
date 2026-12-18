"""Classify and render reviewed OpenTofu resource changes."""

import re

from plan_rendering import ACTIONS, HOSTING_RENDERERS, ZONE_RENDERERS, code, concealed, sensitive_field
from stack_profiles import PROFILES

# These remote identifiers are computed by the provider. Keep their unknown
# masks in the fingerprint, but do not treat them as unreviewable inputs.
COMPUTED_IDENTIFIERS = {"id", "etag", "node_id", "ruleset_id"}
VISIBILITY_FIELDS = {"visibility", "visibility_level", "private"}
REPOSITORY_RISK_FIELDS = VISIBILITY_FIELDS | {"archived", "default_branch"}
# Organization settings whose value is one fixed word, shown in previews. Free text, such as the billing email,
# shows only that it changed.
ORGANIZATION_PERMISSIONS = {"read", "write", "admin", "none"}


# The security settings each resource type holds, and nothing else. A repository's dependency security settings
# are one `enabled` field each, and deleting the resource turns the setting off. The organization settings hold
# the security defaults for new repositories; the resource is a singleton, so creating it would overwrite every live
# setting (classify_change blocks a create: the stack adopts them with imports.txt) and deleting it resets them.
SECURITY_SETTINGS = {"github_repository_vulnerability_alerts", "github_repository_dependabot_security_updates"}
ORGANIZATION_SETTINGS = "github_organization_settings"


def security_fields(resource_type, fields):
    """The fields, out of a change's fields, that are security settings of the resource type."""
    if resource_type in SECURITY_SETTINGS:
        return {"enabled"}
    if resource_type == ORGANIZATION_SETTINGS:
        return {field for field in fields if field.endswith("_enabled_for_new_repositories")}
    return set()


def weakens_security(resource):
    """Whether a change leaves a security setting anything other than on: it deletes or replaces the resource,
    creates it with a setting not on, or moves a setting from on, or from unset, to anything other than on."""
    change = resource["change"]
    actions = change["actions"]
    before, after = change.get("before") or {}, change.get("after") or {}
    fields = security_fields(resource.get("type"), before.keys() | after.keys())
    if not fields:
        return False
    if "delete" in actions:
        return True
    if "create" in actions:
        return any(after.get(field) is not True for field in fields)
    return any(before.get(field) != after.get(field) and after.get(field) is not True for field in fields)


ZERO_VALUES = (0, False, "", [], {})


def immaterial_drift(plan, resource):
    """A refresh that only moved provider-computed fields, such as a status, or filled an unset field with its
    zero value, such as a wait timer of 0. Without the provider schema, no field counts as computed."""
    change = resource["change"]
    before, after = change.get("before"), change.get("after")
    if resource.get("mode") != "managed" or change["actions"] != ["update"] or not (
        isinstance(before, dict) and isinstance(after, dict)
    ):
        return False
    provider = plan.get("_provider_schemas", {}).get(resource.get("provider_name"), {})
    attributes = provider.get("resource_schemas", {}).get(resource.get("type"), {}).get("block", {}).get("attributes", {})
    for field in before.keys() | after.keys():
        old, new = before.get(field), after.get(field)
        if old == new:
            continue
        spec = attributes.get(field, {})
        computed_only = spec.get("computed") and not spec.get("optional") and not spec.get("required")
        filled_default = old is None and any(new == zero and type(new) is type(zero) for zero in ZERO_VALUES)
        if not (computed_only or filled_default):
            return False
    return True


def has_material_drift(plan):
    for resource in plan.get("resource_drift", []):
        change = resource["change"]
        before, after = change.get("before"), change.get("after")
        # GitHub sends a different HTTP ETag on create and on the first read.
        # Ignore only that provider metadata. Rule settings still must match.
        if not (
            resource.get("mode") == "managed"
            and resource.get("type") == "github_repository_ruleset"
            and resource.get("provider_name") == "registry.opentofu.org/integrations/github"
            and change["actions"] == ["update"]
            and isinstance(before, dict) and isinstance(after, dict)
            and after == {**before, "etag": after.get("etag")}
        ) and not immaterial_drift(plan, resource):
            return True
    return False


def output_policy(plan, risk_policy):
    policy = "no-changes"
    for change in plan.get("output_changes", {}).values():
        actions = tuple(change["actions"])
        if actions == ("no-op",):
            continue
        if actions not in {("create",), ("update",), ("delete",)} or concealed(change.get("after_unknown", False)):
            return "blocked"
        if actions == ("delete",):
            policy = risk_policy
        elif policy == "no-changes":
            policy = "routine"
    return policy


def render_output_changes(plan):
    return "\n".join(
        f"- {ACTIONS.get(tuple(change['actions']), 'Change')} root output {code(name)} (value omitted)"
        for name, change in sorted(plan.get("output_changes", {}).items())
        if change["actions"] != ["no-op"]
    )


def configured_expressions(plan, address):
    address = re.sub(r'\[(?:[0-9]+|"(?:[^"\\]|\\.)*")\]', "", address)
    module = plan.get("configuration", {}).get("root_module", {})
    while address.startswith("module."):
        _, name, address = address.split(".", 2)
        module = module.get("module_calls", {}).get(name, {}).get("module", {})
    for resource in module.get("resources", []):
        if resource["address"] == address:
            return resource.get("expressions", {})
    return None


def configured_fields(plan, address):
    expressions = configured_expressions(plan, address)
    return None if expressions is None else set(expressions)


RESOURCE_NAME = r"[a-zA-Z_][a-zA-Z0-9_-]*"


def bound_unknowns(plan, resource, profile):
    """The unknown fields the profile binds to a resource this plan creates, each with the reference it waits for.

    A binding names one field of one exact resource, such as the website's `www` record content, and the
    attribute it must come from, such as a new Pages project's subdomain. The configuration expression must reference
    exactly that one attribute: OpenTofu lists the attribute and its resource address and nothing else.

    Plan JSON shows only an expression's references, so `${x}` and `${x}.suffix` look the same. Reviewers see the
    reference in the preview and must review the expression itself in the PR diff.
    """
    bindings = PROFILES[profile].unknown_bindings if profile in PROFILES else ()
    after = resource["change"].get("after")
    found = {}
    for binding in bindings:
        if (
            resource.get("type") != binding.type or resource.get("provider_name") != binding.provider
            or resource.get("module_address") or not isinstance(after, dict) or not binding.target(after)
        ):
            continue
        expression = (configured_expressions(plan, resource.get("address", "")) or {}).get(binding.field) or {}
        references = set(expression.get("references") or [])
        attribute = re.compile(rf"({re.escape(binding.source_type)}\.{RESOURCE_NAME})\.{re.escape(binding.source_attribute)}")
        matches = [match for match in map(attribute.fullmatch, references) if match]
        if not matches or len(matches) > 1 and not binding.many or references - {
            part for match in matches for part in (match[0], match[1])
        }:
            continue
        created = {
            item["address"] for item in plan.get("resource_changes", [])
            if item.get("mode") == "managed" and not item.get("module_address") and "create" in item["change"]["actions"]
        }
        if all(match[1] in created for match in matches):
            found[binding.field] = ", ".join(sorted(match[0] for match in matches))
    return found


UNCONFIGURED = object()


def nested_unknowns(mask, attributes, configured):
    """Drop unknown marks on nested attributes the provider computes and the configuration doesn't set.

    `configured` is the attribute's constant configuration, or UNCONFIGURED when it isn't a constant, in which
    case only computed-only attributes are dropped.
    """
    if isinstance(mask, list):
        return [nested_unknowns(
            item, attributes,
            configured[index] if isinstance(configured, list) and index < len(configured) else UNCONFIGURED,
        ) for index, item in enumerate(mask)]
    if not isinstance(mask, dict):
        return mask
    kept = {}
    for name, value in mask.items():
        spec = attributes.get(name, {})
        known_config = isinstance(configured, dict)
        if spec.get("computed") and not spec.get("required") and (
            not spec.get("optional") or known_config and name not in configured
        ):
            continue
        nested = (spec.get("nested_type") or {}).get("attributes")
        if nested and not isinstance(value, bool):
            value = nested_unknowns(value, nested, configured.get(name, UNCONFIGURED) if known_config else UNCONFIGURED)
        kept[name] = value
    return kept


def change_unknowns(plan, resource, profile=None):
    change = resource["change"]
    unknown = change.get("after_unknown", {})
    after = change.get("after") or {}
    if not isinstance(unknown, dict):
        return unknown
    provider = plan.get("_provider_schemas", {}).get(resource.get("provider_name"), {})
    schema = provider.get("resource_schemas", {}).get(resource.get("type"), {})
    attributes = schema.get("block", {}).get("attributes", {})
    configured = configured_fields(plan, resource.get("address", ""))
    computed_only = {
        name for name, spec in attributes.items()
        if spec.get("computed") and not spec.get("required")
        and (not spec.get("optional") or configured is not None and name not in configured)
    }
    if resource.get("provider_name") == "registry.opentofu.org/cloudflare/cloudflare" and resource.get("type") == "cloudflare_dns_record":
        computed_only |= {"id", "created_on", "modified_on", "comment_modified_on", "tags_modified_on", "meta", "proxiable"}
    if not attributes and change["actions"] in (["create"], ["delete", "create"], ["create", "delete"]):
        computed_only |= COMPUTED_IDENTIFIERS - (configured or set())
    # A bound field may wait only for its references, whether or not part of it is already known.
    bound = set(bound_unknowns(plan, resource, profile))
    # Provider schemas don't mark nested blocks computed. A block the configuration doesn't set,
    # such as a new repository's security_and_analysis, only ever holds values the provider chose.
    if configured is not None:
        computed_only |= set(schema.get("block", {}).get("block_types", {})) - configured
    expressions = configured_expressions(plan, resource.get("address", "")) or {}
    kept = {}
    for field, value in unknown.items():
        if field in bound or field in computed_only and field not in after:
            continue
        nested = (attributes.get(field, {}).get("nested_type") or {}).get("attributes")
        if nested and not isinstance(value, bool):
            value = nested_unknowns(value, nested, (expressions.get(field) or {}).get("constant_value", UNCONFIGURED))
        kept[field] = value
    return kept


def classify_change(plan, resource, profile=None):
    change = resource["change"]
    actions = tuple(change["actions"])
    before, after = change.get("before"), change.get("after")
    if (
        resource.get("mode") != "managed" or actions not in ACTIONS
        or ("create" == actions[0] and "delete" not in actions and before is not None)
        or ("delete" == actions[0] and "create" not in actions and after is not None)
        or (actions != ("create",) and not isinstance(before, dict))
        or (actions != ("delete",) and not isinstance(after, dict))
        or not (before or after)
        or concealed(change_unknowns(plan, resource, profile))
    ):
        return "blocked"
    before, after = before or {}, after or {}
    resource_type = resource.get("type")
    if resource_type == ORGANIZATION_SETTINGS and actions == ("create",):
        return "blocked"
    if resource_type == "github_repository":
        if "delete" in actions and before.get("archive_on_destroy"):
            return "blocked"
        if actions == ("create",) and (
            not after.get("name") or after.get("visibility") not in {"private", "internal", "public"}
            or any(sensitive_field(change.get("after_sensitive", {}), field) for field in ("name", "visibility"))
        ):
            return "blocked"
        if actions == ("update",):
            deprecated = "ignore_vulnerability_alerts_during_read"
            if before.get(deprecated) != after.get(deprecated) and not (
                before.get(deprecated) is None and after.get(deprecated) is False
            ):
                return "blocked"
            if before.get("name") != after.get("name") or before.get("archived") != after.get("archived"):
                return "risk"
    if "delete" in actions or weakens_security(resource):
        return "risk"
    if actions == ("create",):
        return "risk" if any(after.get(field) in ("public", "internal") for field in VISIBILITY_FIELDS) else "routine"
    if resource.get("type") == "github_repository_ruleset" or any(
        before.get(field) != after.get(field) for field in REPOSITORY_RISK_FIELDS
    ):
        return "risk"
    return "routine"


def repository_risk(resource):
    """Whether a high-impact change touches the repository itself, not only a delete inside it.

    Repository deletes and replacements, renames, visibility, archiving, default
    branch, rulesets, public creations and turning off a dependency security
    setting need the repository-risk opt-in. Other deletes and replacements, such
    as turning off Pages, need the delete opt-in.
    """
    change = resource["change"]
    actions = tuple(change["actions"])
    before, after = change.get("before") or {}, change.get("after") or {}
    # Turning off a new-repository security default weakens every repository the organization creates next.
    if resource.get("type") == "github_repository_ruleset" or weakens_security(resource):
        return True
    # Deleting the organization settings also resets the organization's billing email.
    if resource.get("type") == ORGANIZATION_SETTINGS:
        return "delete" in actions
    if resource.get("type") == "github_repository" and actions != ("update",):
        return True
    if "create" in actions and any(after.get(field) in ("public", "internal") for field in VISIBILITY_FIELDS):
        return True
    if "delete" in actions:
        return False
    return before.get("name") != after.get("name") or any(
        before.get(field) != after.get(field) for field in REPOSITORY_RISK_FIELDS
    )


ABSENT = object()


def child(value, key, default):
    if isinstance(value, dict):
        return value.get(key, default)
    if isinstance(value, list) and isinstance(key, int):
        return value[key] if key < len(value) else default
    return default


def marked_values(value, mask):
    """Collect scalar values so unmarked copies cannot reveal a sensitive attribute."""
    if value is None:
        return
    if isinstance(value, (list, dict)):
        items = enumerate(value) if isinstance(value, list) else value.items()
        for key, item in items:
            hidden = mask is True or key == "env_vars"
            yield from marked_values(item, True if hidden else child(mask, key, False))
    elif concealed(mask):
        yield type(value), value


def differences(path, old, new, before_mask, after_mask, unknown, secrets, environment=False):
    masks = (before_mask, after_mask, unknown)
    if environment:
        sides = (old, new)
        maps = all(side is ABSENT or side is None or isinstance(side, dict) for side in sides)
        if not maps or any(mask is True or isinstance(mask, list) for mask in masks):
            if old != new or concealed(unknown):
                yield f"- {code(path)}: _sensitive_"
            return
        for key in sorted({k for v in (old, new, unknown) if isinstance(v, dict) for k in v}):
            left, right = child(old, key, ABSENT), child(new, key, ABSENT)
            pending = concealed(child(unknown, key, False))
            if left == right and not pending:
                continue
            status = "changed"
            if left is ABSENT:
                status = "added"
            elif right is ABSENT and not pending:
                status = "removed"
            yield f"- {code(path + '.' + key)}: {status}"
        return
    values = (old, new, *masks)
    containers = {type(value) for value in values if isinstance(value, (dict, list))}
    # Only descend when both sides and their masks share a shape.
    if len(containers) == 1 and not any(mask is True for mask in masks) and all(
        value is ABSENT or isinstance(value, (dict, list)) for value in (old, new)
    ):
        if dict in containers:
            keys = sorted({key for value in values if isinstance(value, dict) for key in value})
        else:
            keys = range(max(len(value) for value in values if isinstance(value, list)))
        if keys:
            for key in keys:
                name = f"{path}[{key}]" if isinstance(key, int) else f"{path}.{key}" if path else key
                yield from differences(name, child(old, key, ABSENT), child(new, key, ABSENT),
                                       *(child(mask, key, False) for mask in masks), secrets, key == "env_vars")
            return
    if type(old) is type(new) and old == new and not concealed(unknown):
        return
    if concealed(before_mask) or concealed(after_mask) or (
        secrets and any(item in secrets for value in (old, new) for item in marked_values(value, True))
    ):
        detail = "_sensitive_"
    else:
        before = "_absent_" if old is ABSENT else code(old)
        after = "_absent_" if new is ABSENT else code(new)
        detail = f"{before} → " + ("_known after apply_" if concealed(unknown) else after)
    yield f"- {code(path or '(resource)')}: {detail}"


def plan_secrets(resources):
    secrets = set()
    for resource in resources:
        change = resource["change"]
        for side in ("before", "after"):
            for mask in ("before_sensitive", "after_sensitive"):
                secrets.update(marked_values(change.get(side), change.get(mask, False)))
    return secrets


def render_change(resource, secrets=None):
    change = resource["change"]
    actions = tuple(change["actions"])
    before, after = change.get("before") or {}, change.get("after") or {}
    unknown = change.get("after_unknown", {})
    lines = [f"**{ACTIONS[actions]}** {code(resource['address'])}"]
    kind = resource["type"]
    if kind not in HOSTING_RENDERERS and kind not in ZONE_RENDERERS and kind not in SECURITY_SETTINGS | {
        "github_issue_label", "github_repository", "github_repository_ruleset",
        "cloudflare_dns_record", "cloudflare_account_token", ORGANIZATION_SETTINGS,
    }:
        masks = (change.get("before_sensitive", False), change.get("after_sensitive", False))
        if secrets is None:
            secrets = plan_secrets([resource])
        lines.extend(differences("", before, after, *masks, unknown, secrets))
        return "\n".join(lines)
    ruleset = resource["type"] == "github_repository_ruleset"
    # A label's fields are short display strings; code() escapes any markup in them.
    label = resource["type"] == "github_issue_label"
    for field in sorted(before.keys() | after.keys()):
        old, new = before.get(field), after.get(field)
        if old == new and not sensitive_field(unknown, field):
            continue
        sensitive = any(sensitive_field(change.get(mask, {}), field)
                        for mask in ("before_sensitive", "after_sensitive"))
        if sensitive:
            detail = "_sensitive_"
        elif sensitive_field(unknown, field):
            detail = "_known after apply_"
        elif all(value is None or isinstance(value, bool) for value in (old, new)) or (
            field in VISIBILITY_FIELDS and all(
                value is None or value in ("private", "public", "internal") for value in (old, new)
            )
        ) or (
            field == "default_repository_permission" and resource["type"] == "github_organization_settings"
            and all(value is None or value in ORGANIZATION_PERMISSIONS for value in (old, new))
        ):
            detail = f"{code(old)} → {code(new)}"
        elif ruleset and field in {"conditions", "rules", "bypass_actors"}:
            detail = f"{code(compact_rules(old))} → {code(compact_rules(new))}"
        elif label and field in {"name", "color", "description"} and all(
            value is None or isinstance(value, str) for value in (old, new)
        ):
            detail = f"{code(old)} → {code(new)}"
        elif field in {"name", "repository", "environment", "target", "enforcement"} and all(
            value is None or isinstance(value, str) and value.replace("-", "").replace("_", "").replace(".", "").isalnum()
            for value in (old, new)
        ):
            detail = f"{code(old)} → {code(new)}"
        else:
            detail = "changed"
        lines.append(f"- {code(field)}: {detail}")
    return "\n".join(lines)


def compact_rules(value):
    if isinstance(value, dict):
        return {key: compact_rules(item) for key, item in value.items()
                if item is not None and item is not False and item != []}
    if isinstance(value, list):
        return [compact_rules(item) for item in value]
    return value
