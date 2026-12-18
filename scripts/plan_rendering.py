#!/usr/bin/env python3
"""Render sanitized OpenTofu plan fields."""

import html
import json
from pathlib import Path
import re
import sys


FIELDS = (
    "name", "type", "content", "ttl", "proxied", "private_routing", "priority", "data",
    "settings", "comment", "tags", "include_shadow_metadata",
)
GITHUB_FIELDS = (
    "name", "visibility", "description", "is_template", "topics",
    "homepage_url", "has_issues", "has_projects", "has_wiki", "has_discussions", "has_downloads",
    "allow_merge_commit", "allow_squash_merge", "allow_rebase_merge", "allow_auto_merge",
    "allow_update_branch", "delete_branch_on_merge", "merge_commit_message", "merge_commit_title",
    "squash_merge_commit_message", "squash_merge_commit_title",
)
DNSSEC_FIELDS = ("status", "dnssec_multi_signer", "dnssec_presigned", "dnssec_use_nsec3")
ACTIONS = {
    ("create",): "Create",
    ("update",): "Update",
    ("delete",): "Delete",
    ("delete", "create"): "Replace",
    ("create", "delete"): "Replace",
}


class PreviewError(Exception):
    pass


def code(value):
    return literal(json.dumps(value, ensure_ascii=True))


def literal(text):
    encoded = html.escape(text)
    # Keep Markdown syntax, table separators, and mentions inside the rendered cell.
    encoded = re.sub(r"[|@\[\]`*_!~\\]", lambda match: f"&#{ord(match[0])};", encoded)
    return f"<code>{encoded}</code>"


def txt_content(values, field):
    """Show quoted TXT content as DNS writes it, instead of JSON-escaping its quotes."""
    content = (values or {}).get(field)
    if (
        field == "content" and (values or {}).get("type") == "TXT" and isinstance(content, str)
        and re.fullmatch(r'"[\x20-\x7e]*"', content)
    ):
        return literal(content)
    return None


def concealed(marker):
    if isinstance(marker, bool):
        return marker
    if isinstance(marker, dict):
        return any(concealed(value) for value in marker.values())
    if isinstance(marker, list):
        return any(concealed(value) for value in marker)
    raise PreviewError("The plan has unexpected sensitivity or unknown-value metadata.")


def side(values, unknown, field):
    if sensitive_field(unknown, field):
        return "_known after apply_"
    if values is None or values.get(field) is None:
        return "—"
    return code(values[field])


def sensitive_field(mask, field):
    if isinstance(mask, bool):
        return mask
    if isinstance(mask, dict):
        return concealed(mask.get(field, False))
    raise PreviewError("The plan has unexpected sensitivity metadata.")


def verification_txt(values):
    if values is None or values.get("type") != "TXT":
        return False
    content = values.get("content")
    return isinstance(content, str) and content.lstrip(' "').startswith(
        ("atlassian-domain-verification=", "google-site-verification=")
    )


def masked_side(change, values, field, unknown=False):
    if any(sensitive_field(change[mask], field) for mask in ("before_sensitive", "after_sensitive")):
        return "—" if values is None or values.get(field) is None else "_sensitive_"
    return side(values, unknown, field)


def render_zone_setting(resource, plan=None, bound=None):
    change = resource["change"]
    before, after = change["before"], change["after"]
    setting = (after or before or {}).get("setting_id")
    label = "_sensitive_" if any(
        sensitive_field(change[mask], "setting_id") for mask in ("before_sensitive", "after_sensitive")
    ) else code(setting)
    old = masked_side(change, before, "value")
    new = masked_side(change, after, "value", change["after_unknown"])
    return "\n".join([
        f"**{ACTIONS[tuple(change['actions'])]}** {code(resource['address'])}", "",
        "| Zone setting | Before | After |", "| --- | --- | --- |",
        f"| {label} | {old} | {new} |",
    ])


def render_dnssec(resource, plan=None, bound=None):
    # Key material and DS values are computed by Cloudflare, not reviewed inputs.
    change = resource["change"]
    lines = [f"**{ACTIONS[tuple(change['actions'])]}** {code(resource['address'])}", "",
             "| Field | Before | After |", "| --- | --- | --- |"]
    for field in DNSSEC_FIELDS:
        old = masked_side(change, change["before"], field)
        new = masked_side(change, change["after"], field, change["after_unknown"])
        if old != "—" or new != "—":
            lines.append(f"| {field} | {old} | {new} |")
    return "\n".join(lines)


ZONE_RENDERERS = {
    "cloudflare_zone_setting": render_zone_setting,
    "cloudflare_zone_dnssec": render_dnssec,
}


def heading(resource):
    return [f"**{ACTIONS[tuple(resource['change']['actions'])]}** {code(resource['address'])}", "",
            "| Field | Before | After |", "| --- | --- | --- |"]


def derived_side(change, values, field, describe, unknown=False):
    """Describe one field in reviewer terms, keeping sensitive and unknown values hidden."""
    if values is None:
        return "—"
    if any(sensitive_field(change[mask], field) for mask in ("before_sensitive", "after_sensitive")):
        return "_sensitive_"
    if unknown and sensitive_field(change["after_unknown"], field):
        return "_known after apply_"
    return describe(values.get(field))


def field_rows(change, fields):
    rows = []
    for field in fields:
        old = masked_side(change, change["before"], field)
        new = masked_side(change, change["after"], field, change["after_unknown"])
        if old != "—" or new != "—":
            rows.append(f"| {field} | {old} | {new} |")
    return rows


def derived_row(change, label, field, describe):
    old = derived_side(change, change["before"], field, describe)
    new = derived_side(change, change["after"], field, describe, unknown=True)
    return [f"| {label} | {old} | {new} |"] if old != "—" or new != "—" else []


def waits_for(reference):
    """Name the one reference a bound unknown value waits for, after its "known after apply" label."""
    return f" ← {literal(reference)}" if reference else ""


def secret_row(change, label, fields, reference=None):
    """Report whether a secret exists and changes, never its value, whatever the sensitivity marks say."""
    before, after, unknown = change["before"], change["after"], change["after_unknown"]
    old_values = None if before is None else [before.get(field) for field in fields]
    new_values = None if after is None else [after.get(field) for field in fields]
    has_old = old_values is not None and any(value is not None for value in old_values)
    old = "_sensitive_" if has_old else "—"
    if after is not None and any(sensitive_field(unknown, field) for field in fields):
        new = "_sensitive (known after apply)_" + waits_for(reference)
    elif new_values is None or all(value is None for value in new_values):
        new = "—"
    elif has_old:
        new = "_sensitive (unchanged)_" if old_values == new_values else "_sensitive (changed)_"
    else:
        new = "_sensitive_"
    return [f"| {label} | {old} | {new} |"]


def list_tables(change, field, label, rows, unknown):
    """A list field as one table when it is unchanged, or as before and after tables when it changes.

    `rows` turns the list into table lines, and `unknown` says whether the planned list is unknown.
    """
    before, after = change["before"], change["after"]
    if any(sensitive_field(change[mask], field) for mask in ("before_sensitive", "after_sensitive")):
        return ["", f"{label}: _sensitive_"]
    if unknown:
        return ["", f"{label}: _known after apply_"]
    if before is not None and after is not None and before.get(field) == after.get(field):
        return ["", f"{label}: unchanged", ""] + rows(after.get(field) or [])
    single = before is None or after is None
    lines = []
    for side_label, values in ((label if single else f"{label} before", before),
                               (label if single else f"{label} after", after)):
        if values is not None:
            lines += ["", f"{side_label}:", ""] + rows(values.get(field) or [])
    return lines


def render_pages_project(resource, plan=None, bound=None):
    def deployment(source):
        if source is None:
            return "Direct Upload (no Git source)"
        if isinstance(source, dict):
            config = source.get("config") or {}
            return "Git source " + code({
                key: value for key, value in (
                    ("type", source.get("type")), ("owner", config.get("owner")), ("repo", config.get("repo_name")),
                ) if value is not None
            })
        return "Git source"

    change = resource["change"]
    lines = heading(resource) + field_rows(change, ("name", "production_branch"))
    lines += derived_row(change, "deployment", "source", deployment)
    lines += derived_row(change, "build_config", "build_config", lambda value: "—" if value is None else code(value))
    return "\n".join(lines)


def render_repository_environment(resource, plan=None, bound=None):
    def branches(policy):
        policy = policy[0] if isinstance(policy, list) and policy else policy
        if not policy:
            return "all branches"
        if policy.get("custom_branch_policies"):
            return "selected branches (custom branch policies)"
        if policy.get("protected_branches"):
            return "protected branches"
        return code(policy)

    change = resource["change"]
    lines = heading(resource) + field_rows(
        change, ("repository", "environment", "wait_timer", "can_admins_bypass", "prevent_self_review"),
    )
    lines += derived_row(change, "deployment branches", "deployment_branch_policy", branches)
    lines += derived_row(change, "reviewers", "reviewers", lambda value: "—" if not value else code(value))
    return "\n".join(lines)


def render_deployment_policy(resource, plan=None, bound=None):
    change = resource["change"]
    return "\n".join(heading(resource) + field_rows(
        change, ("repository", "environment", "branch_pattern", "tag_pattern"),
    ))


# Every attribute that may hold an environment secret's value. The preview hides them all.
HIDDEN_SECRET_FIELDS = ("value", "plaintext_value", "encrypted_value", "value_encrypted")


def render_environment_secret(resource, plan=None, bound=None):
    change = resource["change"]
    lines = heading(resource) + field_rows(change, ("repository", "environment", "secret_name"))
    lines += secret_row(change, "value", HIDDEN_SECRET_FIELDS, (bound or {}).get("value"))
    return "\n".join(lines)


def render_pages_domain(resource, plan=None, bound=None):
    change = resource["change"]
    return "\n".join(heading(resource) + field_rows(change, ("name", "project_name", "status")))


HOST_MATCH = re.compile(r'http\.host eq "([A-Za-z0-9.-]+)"')


def rule_rows(rules):
    """One row per ruleset rule: what it matches and, for redirects, where it sends the request."""
    rows = ["| Rule | Enabled | Match | Action | Status | Target | Query string |",
            "| --- | --- | --- | --- | --- | --- | --- |"]
    for rule in rules:
        expression = rule.get("expression")
        host = HOST_MATCH.fullmatch(expression) if isinstance(expression, str) else None
        match = (f"host {literal(host[1])}" if host
                 else literal(expression) if isinstance(expression, str) else code(expression))
        redirect = ((rule.get("action_parameters") or {}).get("from_value")) or {}
        target = redirect.get("target_url") or {}
        if isinstance(target.get("expression"), str):
            destination = literal(target["expression"])
        elif target.get("value") is not None:
            destination = code(target["value"])
        else:
            destination = "—"
        keep = redirect.get("preserve_query_string")
        enabled = rule.get("enabled")
        rows.append("| {} | {} | {} | {} | {} | {} | {} |".format(
            "—" if rule.get("ref") is None else code(rule["ref"]),
            "yes" if enabled is True or enabled is None else "no",
            match, code(rule.get("action")),
            "—" if redirect.get("status_code") is None else code(redirect["status_code"]),
            destination, "kept" if keep is True else "dropped" if keep is False else "—",
        ))
    return rows


def render_ruleset(resource, plan=None, bound=None):
    change = resource["change"]
    lines = heading(resource) + field_rows(change, ("name", "kind", "phase", "zone_id", "account_id", "description"))
    after = change["after"]
    # Only a wholly unknown rule list; computed rule IDs and refs aren't shown.
    unknown = after is not None and after.get("rules") is None and sensitive_field(change["after_unknown"], "rules")
    lines += list_tables(change, "rules", "Rules", rule_rows, unknown)
    return "\n".join(lines)


def unknown_row(change, label, field, describe, reference=None):
    """A row whose planned value may wait for a reference, shown after its "known after apply" label."""
    row = derived_row(change, label, field, describe)
    if row and reference and row[0].endswith(" _known after apply_ |"):
        row = [row[0][:-2] + waits_for(reference) + " |"]
    return row


def render_access_application(resource, plan=None, bound=None):
    def policies(value):
        if not value:
            return "—"
        return code([{key: item for key, item in policy.items() if item is not None} for policy in value])

    change = resource["change"]
    lines = heading(resource) + field_rows(
        change, ("name", "type", "domain", "zone_id", "account_id", "session_duration"),
    )
    lines += derived_row(change, "destinations", "destinations", lambda value: "—" if not value else code(value))
    lines += unknown_row(change, "policies", "policies", policies, (bound or {}).get("policies"))
    return "\n".join(lines)


def access_rules(rules):
    """An include list by kind of rule. Emails show only how many there are; other rules show their kinds."""
    if not rules:
        return "—"
    counts = {}
    for rule in rules:
        kinds = [key for key, value in (rule or {}).items() if value is not None] or ["empty rule"]
        for kind in kinds:
            counts[kind] = counts.get(kind, 0) + 1
    parts = []
    for kind, count in sorted(counts.items()):
        if kind == "email":
            parts.append(f"{count} email{'' if count == 1 else 's'}")
        elif kind == "service_token" and count == 1:
            token = next(rule["service_token"] for rule in rules if (rule or {}).get("service_token") is not None)
            parts.append("service token " + code(token.get("token_id")) if isinstance(token, dict) else
                         "service token")
        else:
            parts.append(literal(kind) + ("" if count == 1 else f" × {count}"))
    return ", ".join(parts)


def render_access_policy(resource, plan=None, bound=None):
    change = resource["change"]
    lines = heading(resource) + field_rows(change, ("name", "decision", "account_id", "session_duration"))
    for field in ("include", "require", "exclude"):
        lines += unknown_row(change, field, field, access_rules, (bound or {}).get(field))
    return "\n".join(lines)


def render_access_service_token(resource, plan=None, bound=None):
    change = resource["change"]
    lines = heading(resource) + field_rows(change, ("name", "zone_id", "account_id", "duration", "client_id"))
    lines += secret_row(change, "client_secret", ("client_secret",))
    return "\n".join(lines)


# The website hosting stack's resources. Its DNS records use the DNS record table,
# and anything else falls back to the generic field summary.
HOSTING_RENDERERS = {
    "cloudflare_pages_project": render_pages_project,
    "cloudflare_pages_domain": render_pages_domain,
    "cloudflare_ruleset": render_ruleset,
    "github_repository_environment": render_repository_environment,
    "github_repository_environment_deployment_policy": render_deployment_policy,
    "github_actions_environment_secret": render_environment_secret,
    "cloudflare_zero_trust_access_application": render_access_application,
    "cloudflare_zero_trust_access_policy": render_access_policy,
    "cloudflare_zero_trust_access_service_token": render_access_service_token,
}


def render(filename, purpose="preview", profile="cloudflare-zone"):
    from reviewed_plan import bound_unknowns, plan_secrets, render_change
    from stack_profiles import profile_settings

    settings = profile_settings(profile)
    renderers, resource_type, fields = settings.renderers, settings.table_type, settings.table_fields
    github = resource_type == "github_repository"
    plan = json.loads(Path(filename).read_text())
    if plan["format_version"].split(".")[0] != "1":
        raise PreviewError("The plan uses an unsupported JSON format.")

    lines = []
    if purpose != "preview" and (
        plan.get("errored") is not False or plan.get("complete", True) is not True
        or plan.get("deferred_changes")
        or purpose == "verify" and any(
            output["actions"] != ["no-op"] for output in plan.get("output_changes", {}).values()
        )
    ):
        raise PreviewError("The plan is incomplete or contains output changes.")
    rendered = 0
    resources = plan.get("resource_changes", [])
    secrets = plan_secrets(resources)
    for resource in resources:
        change = resource["change"]
        actions = tuple(change["actions"])
        if change.get("importing") or resource.get("previous_address") or resource.get("deposed"):
            raise PreviewError("The preview contains an import, move, or deposed object.")
        if actions == ("no-op",):
            continue
        if len(actions) == 2 and purpose == "plan":
            raise PreviewError("Replacement requires an explicitly reviewed high-impact plan.")
        if (
            purpose != "verify" and (len(actions) == 1 or settings.renders_replacements) and actions in ACTIONS
            and resource["mode"] == "managed" and resource["type"] in renderers
        ):
            lines.extend(["", renderers[resource["type"]](resource, plan, bound_unknowns(plan, resource, profile))])
            rendered += 1
            continue
        if purpose != "verify" and actions in ACTIONS and (
            resource["type"] != resource_type or len(actions) == 2
        ):
            lines.extend(["", render_change(resource, secrets)])
            rendered += 1
            continue
        if github and purpose != "verify" and actions in ACTIONS:
            before, after = change["before"] or {}, change["after"] or {}
            new_fields = (before.keys() | after.keys()) - set(GITHUB_FIELDS)
            if (
                actions == ("update",) and any(before.get(key) != after.get(key) for key in new_fields)
            ):
                lines.extend(["", render_change(resource, secrets)])
                rendered += 1
                continue
        if resource["mode"] != "managed" or resource["type"] != resource_type or actions not in ACTIONS:
            raise PreviewError("The preview contains a change outside the supported stack operations.")
        if purpose == "verify":
            raise PreviewError("Fresh read-only verification found changes.")
        if purpose in {"plan", "delete-plan"} and (
            (actions not in {("create",), ("update",)} and (purpose, actions) != ("delete-plan", ("delete",)))
            or (not github and not re.fullmatch(rf"{resource_type}\.[a-z_][a-z0-9_]*", resource["address"]))
        ):
            raise PreviewError("The plan contains an operation outside the supported apply policy.")

        before, after = change["before"], change["after"]
        bound = bound_unknowns(plan, resource, profile)
        old_mask, new_mask = change["before_sensitive"], change["after_sensitive"]
        unknown = change["after_unknown"]
        if not isinstance(unknown, (bool, dict)):
            raise PreviewError("The plan has unexpected unknown-value metadata.")

        state_only = (
            actions == ("update",) and before == after and old_mask != new_mask and not concealed(unknown)
        )
        action = "State-only sensitivity update" if state_only else ACTIONS[actions]
        lines.extend(["", f"**{action}** {code(resource['address'])}", "",
                      "| Field | Before | After |", "| --- | --- | --- |"])
        # Imported state may predate the sensitivity marks in the configuration.
        verification = not github and (verification_txt(before) or verification_txt(after))
        for field in fields:
            if (
                sensitive_field(old_mask, field)
                or sensitive_field(new_mask, field)
                or (field == "content" and verification)
            ):
                old_value = (before or {}).get(field)
                new_value = (after or {}).get(field)
                old = "_sensitive_" if old_value is not None else "—"
                if sensitive_field(unknown, field):
                    new = "_sensitive (known after apply)_"
                elif new_value is None:
                    new = "—"
                elif actions == ("update",):
                    new = "_sensitive (unchanged)_" if old_value == new_value else "_sensitive (changed)_"
                else:
                    new = "_sensitive_"
            else:
                old = txt_content(before, field) or side(before, False, field)
                new = (not sensitive_field(unknown, field) and txt_content(after, field)) or side(after, unknown, field)
                if sensitive_field(unknown, field):
                    new += waits_for(bound.get(field))
            if old != "—" or new != "—":
                lines.append(f"| {field} | {old} | {new} |")
        rendered += 1

    if not rendered:
        lines.extend(["", settings.no_changes])
    if plan.get("resource_drift"):
        from plan_fingerprint import read_plan
        from reviewed_plan import has_material_drift

        material = has_material_drift(read_plan(filename))
        lines.append("Material drift requires renewed review." if material else "Informational drift")
        lines.extend(f"- {code(resource['address'])}" for resource in plan["resource_drift"])
    return "\n".join(lines).lstrip("\n") + "\n"


if __name__ == "__main__":
    try:
        print(render(*sys.argv[1:]), end="")
    except PreviewError as error:
        sys.exit(str(error))
    except (KeyError, TypeError, ValueError, OSError):
        sys.exit("The plan could not be rendered. Inspect the OpenTofu configuration privately.")
