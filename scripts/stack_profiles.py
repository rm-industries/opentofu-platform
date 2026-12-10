"""Each credential profile's ownership boundary, apply rules and preview layout, in one table.

Adding a profile means adding one `StackProfile` entry to `PROFILES`. Every policy site reads it: the rollout
policy, the reviewed apply check, the post-merge plan summary, the PR preview and the plan renderer.
"""

from collections import namedtuple
import json
import os
from pathlib import Path

from plan_rendering import FIELDS, GITHUB_FIELDS, HOSTING_RENDERERS, ZONE_RENDERERS


def client_root():
    """The client repository: OPENTOFU_CLIENT_ROOT, or the working directory, read at each call. The workflows run
    the platform's code from its own checkout, so this is never the platform itself."""
    return Path(os.environ.get("OPENTOFU_CLIENT_ROOT") or ".").resolve()


def client_config_path():
    """The client repository's configuration, beside its stack registry in the client root.
    OPENTOFU_CLIENT_CONFIG overrides the path."""
    if os.environ.get("OPENTOFU_CLIENT_CONFIG"):
        return Path(os.environ["OPENTOFU_CLIENT_CONFIG"])
    return client_root() / "opentofu-client.json"


def client_config():
    """The client's zone and website names, each None when unset. An unset name's resources are owned by no
    profile."""
    path = client_config_path()
    try:
        config = json.loads(path.read_text())
    except FileNotFoundError:
        config = {}
    website = config.get("website", {}) if isinstance(config, dict) else None
    if not (
        isinstance(config, dict) and isinstance(config.get("zone", ""), str) and isinstance(website, dict)
        and all(isinstance(website.get(key, ""), str) for key in ("repository", "pages_project"))
    ):
        raise ValueError(f"{path}: zone, website.repository and website.pages_project must be strings.")
    return {"zone": config.get("zone"), "repository": website.get("repository"),
            "pages_project": website.get("pages_project")}


def zone_hosts(*prefixes):
    """The zone's apex and the given hosts in it, or nothing without a configured zone."""
    zone = client_config()["zone"]
    return set() if zone is None else {zone, *(f"{prefix}.{zone}" for prefix in prefixes)}


GITHUB_APPLY_BLOCK = (
    "GitHub apply, for repositories or organization settings, requires a supported change and a matching merged "
    "PR preview."
)
HOSTING_APPLY_BLOCK = (
    "Website hosting apply requires changes only to the resources the stack owns, with known values, "
    "and a matching merged PR preview."
)
UNSUPPORTED_APPLY = "Apply requires a plan with supported changes."


def variable(plan, name):
    return ((plan.get("variables") or {}).get(name) or {}).get("value")


def set_to_variable(values, field, plan, name):
    """Whether a resource field holds the stack variable's value, which must itself be set."""
    expected = variable(plan, name)
    return expected is not None and values.get(field) == expected


# One entry of a profile's ownership boundary: a resource type and a predicate on its planned values and the plan.
Owned = namedtuple("Owned", "type owns")

ZONE_OWNED = (
    Owned("cloudflare_zone_dnssec", lambda values, plan: True),
    Owned("cloudflare_zone_setting", lambda values, plan: True),
    # The email records: SPF and null MX at the apex, and DMARC.
    Owned("cloudflare_dns_record", lambda values, plan: (
        values.get("type") in {"TXT", "MX"} and values.get("name") in zone_hosts("_dmarc")
    )),
)


def website_environment(values, plan):
    repository = client_config()["repository"]
    return repository is not None and values.get("repository") == repository and values.get("environment") == "production"


def pages_project(name):
    """Whether the name is the configured Pages project."""
    project = client_config()["pages_project"]
    return project is not None and name == project


# The proxied documentation address (RFC 5737) a redirect-only host points at.
REDIRECT_PLACEHOLDER = "192.0.2.1"


def website_record(values, plan):
    return values.get("name") in zone_hosts("www") and (
        values.get("type") == "CNAME" or values.get("type") == "A" and values.get("content") == REDIRECT_PLACEHOLDER
    )


HOSTING_OWNED = (
    Owned("cloudflare_pages_project", lambda values, plan: pages_project(values.get("name"))),
    Owned("cloudflare_pages_domain", lambda values, plan: pages_project(values.get("project_name"))),
    Owned("cloudflare_account_token", lambda values, plan: set_to_variable(values, "account_id", plan, "cloudflare_account_id")),
    # The website hosts, www and the apex: a CNAME to the Pages project, or the redirect-only placeholder A.
    Owned("cloudflare_dns_record", website_record),
    Owned("cloudflare_ruleset", lambda values, plan: (
        values.get("kind") == "zone" and values.get("phase") == "http_request_dynamic_redirect"
        and set_to_variable(values, "zone_id", plan, "cloudflare_zone_id")
    )),
    Owned("github_repository_environment", website_environment),
    Owned("github_repository_environment_deployment_policy", website_environment),
    Owned("github_actions_environment_secret", website_environment),
)


# A field whose value is unknown until apply because the configuration sets it to one attribute of a resource
# this plan creates. `target` picks the exact resource by its planned values.
UnknownBinding = namedtuple("UnknownBinding", "type provider target field source_type source_attribute")

HOSTING_UNKNOWN_BINDINGS = (
    # The deploy token's value, written straight into the website's production environment secret.
    UnknownBinding(
        "github_actions_environment_secret", "registry.opentofu.org/integrations/github",
        lambda values: website_environment(values, None) and values.get("secret_name") == "CLOUDFLARE_API_TOKEN",
        "value", "cloudflare_account_token", "value",
    ),
    # The Pages project's pages.dev hostname, which the website host's CNAME points at.
    UnknownBinding(
        "cloudflare_dns_record", "registry.opentofu.org/cloudflare/cloudflare",
        lambda values: values.get("type") == "CNAME" and values.get("name") in zone_hosts("www"),
        "content", "cloudflare_pages_project", "subdomain",
    ),
)


def repository_risk_policy(resource):
    from reviewed_plan import repository_risk

    return "repository-risk" if repository_risk(resource) else "delete"


StackProfile = namedtuple("StackProfile", [
    # Ownership: the resources the stack may change, or None for any resource.
    "owned",
    # Ranking: the opt-in that deletes, replacements and output deletes need, and optionally a function that
    # ranks each high-impact resource change instead.
    "risk_policy", "resource_risk_policy",
    # Reviewed apply: the policies an apply accepts, whether a manual dispatch may apply, why a manual dispatch
    # may not delete (None when its explicit confirmation is enough), and why other policies can't apply.
    "apply_policies", "manual_apply", "manual_delete_block", "unsupported_apply",
    # Summaries: why a plan is blocked (None for the generic reason) and what a delete plan needs.
    "block_reason", "delete_notice",
    # Preview layout: per-type renderers, whether replacements use them, and the table for everything else.
    "renderers", "renders_replacements", "table_type", "table_fields", "no_changes",
    # Unknown values: the bound exceptions, and whether nested computed unknowns are dropped.
    "unknown_bindings", "computed_nested_unknowns",
])

PROFILES = {
    "cloudflare-zone": StackProfile(
        owned=ZONE_OWNED, risk_policy="delete", resource_risk_policy=None,
        apply_policies={"routine", "delete"}, manual_apply=True, manual_delete_block=None,
        unsupported_apply=UNSUPPORTED_APPLY,
        block_reason=None, delete_notice="This plan requires explicit confirmation for the high-impact changes.",
        renderers=ZONE_RENDERERS, renders_replacements=False,
        table_type="cloudflare_dns_record", table_fields=FIELDS, no_changes="No DNS changes.",
        unknown_bindings=(), computed_nested_unknowns=False,
    ),
    "github-repositories": StackProfile(
        # repository-risk covers the repositories themselves and output deletes. Deletes inside a repository and
        # turning off Pages need the delete opt-in, unless the plan already needs repository-risk.
        owned=None, risk_policy="repository-risk", resource_risk_policy=repository_risk_policy,
        apply_policies={"routine", "delete", "repository-risk"}, manual_apply=False, manual_delete_block=None,
        unsupported_apply=GITHUB_APPLY_BLOCK,
        block_reason=GITHUB_APPLY_BLOCK, delete_notice="This plan requires explicit opt-in for the high-impact changes.",
        renderers={}, renders_replacements=False,
        table_type="github_repository", table_fields=GITHUB_FIELDS, no_changes="No GitHub changes.",
        unknown_bindings=(), computed_nested_unknowns=False,
    ),
    "website-hosting": StackProfile(
        # Deleting or replacing hosting resources, including rotating the deploy token, needs the delete opt-in,
        # which only the automatic apply after a merge checks.
        owned=HOSTING_OWNED, risk_policy="delete", resource_risk_policy=None,
        apply_policies={"routine", "delete"}, manual_apply=True, manual_delete_block=(
            "Website hosting deletes and replacements apply only after a merge with the preview's delete opt-in."
        ),
        unsupported_apply=UNSUPPORTED_APPLY,
        block_reason=HOSTING_APPLY_BLOCK, delete_notice=(
            "This plan deletes or replaces website hosting resources, such as rotating the deploy token. "
            "It requires the exact delete opt-in in the matching PR."
        ),
        renderers=HOSTING_RENDERERS, renders_replacements=True,
        table_type="cloudflare_dns_record", table_fields=FIELDS, no_changes="No website hosting changes.",
        unknown_bindings=HOSTING_UNKNOWN_BINDINGS, computed_nested_unknowns=True,
    ),
}


def owns(profile, plan, resource):
    """Whether the profile owns every side of a resource change: the before values of what it deletes or
    updates, and the planned values of what it creates or updates."""
    owned = PROFILES[profile].owned
    if owned is None:
        return True
    change = resource["change"]
    sides = [values for values in (change.get("before"), change.get("after")) if values is not None]
    return bool(sides) and all(
        isinstance(values, dict) and any(
            entry.type == resource.get("type") and entry.owns(values, plan) for entry in owned
        )
        for values in sides
    )
