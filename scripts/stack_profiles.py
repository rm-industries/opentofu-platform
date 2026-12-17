"""Each credential profile's ownership boundary, apply rules and preview layout, in one table.

Custom profiles use the generic reviewed-plan rules. Every policy site reads it: the rollout
policy, the reviewed apply check, the post-merge plan summary, the PR preview and the plan renderer.
"""

from collections import namedtuple
import json
import os
from pathlib import Path
import re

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


STAGING_FIELDS = ("pages_project", "environment", "host")
# One DNS label: the non-production host is <host>.<zone>.
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def client_config():
    """The client's zone and website names, each None when unset, and the optional non-production deployment
    (website.staging), None when unset. An unset name's resources are owned by no profile."""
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
    staging = website.get("staging")
    if staging is not None and not (
        isinstance(staging, dict) and set(staging) == set(STAGING_FIELDS)
        and all(isinstance(staging[key], str) and staging[key] for key in STAGING_FIELDS)
        and HOST_LABEL.fullmatch(staging["host"]) and staging["host"] != "www"
        and staging["environment"] != "production" and staging["pages_project"] != website.get("pages_project")
    ):
        raise ValueError(
            f"{path}: website.staging must hold pages_project, environment and host as strings: a project other "
            "than website.pages_project, an environment other than production, and one DNS label other than www."
        )
    return {"zone": config.get("zone"), "repository": website.get("repository"),
            "pages_project": website.get("pages_project"), "staging": staging}


def staging_host():
    """The non-production deployment's host, <host>.<zone>, or None."""
    config = client_config()
    if config["staging"] is None or config["zone"] is None:
        return None
    return f"{config['staging']['host']}.{config['zone']}"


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


# One entry of a profile's ownership boundary: a resource type and a predicate on its planned values, the plan and
# the resource's address.
Owned = namedtuple("Owned", "type owns")

ZONE_OWNED = (
    Owned("cloudflare_zone_dnssec", lambda values, plan, address: True),
    Owned("cloudflare_zone_setting", lambda values, plan, address: True),
    # The email records: SPF and null MX at the apex, and DMARC.
    Owned("cloudflare_dns_record", lambda values, plan, address: (
        values.get("type") in {"TXT", "MX"} and values.get("name") in zone_hosts("_dmarc")
    )),
)


# The service token's credentials, by attribute, and the environment secret each one goes in.
ACCESS_CREDENTIAL_SECRETS = {"client_id": "CF_ACCESS_CLIENT_ID", "client_secret": "CF_ACCESS_CLIENT_SECRET"}


def staging_environment(values):
    """The website repository's non-production environment."""
    config = client_config()
    return config["staging"] is not None and config["repository"] is not None and (
        values.get("repository") == config["repository"]
        and values.get("environment") == config["staging"]["environment"]
    )


def website_environment(values, plan, address=None):
    """The website repository's production environment, or the non-production deployment's named one."""
    config = client_config()
    environments = {"production"} | ({config["staging"]["environment"]} if config["staging"] else set())
    return (
        config["repository"] is not None and values.get("repository") == config["repository"]
        and values.get("environment") in environments
    )


def pages_project(name):
    """Whether the name is the configured Pages project, or the non-production deployment's."""
    config = client_config()
    projects = {config["pages_project"]} | ({config["staging"]["pages_project"]} if config["staging"] else set())
    return name is not None and name in projects


# The proxied documentation address (RFC 5737) a redirect-only host points at.
REDIRECT_PLACEHOLDER = "192.0.2.1"


def website_record(values, plan, address=None):
    return values.get("name") in zone_hosts("www") and (
        values.get("type") == "CNAME" or values.get("type") == "A" and values.get("content") == REDIRECT_PLACEHOLDER
    )


def staging_record(values, plan, address=None):
    """The non-production host: a proxied CNAME, pointing at its Pages project."""
    host = staging_host()
    return host is not None and values.get("name") == host and values.get("type") == "CNAME" and (
        values.get("proxied") is True
    )


def pages_domain(values, plan, address=None):
    """A custom domain of the production project, or the non-production host on its own project."""
    config = client_config()
    name = values.get("project_name")
    if config["pages_project"] is not None and name == config["pages_project"]:
        return True
    return config["staging"] is not None and name == config["staging"]["pages_project"] and (
        values.get("name") == staging_host()
    )


ACCESS_APPLICATION = "cloudflare_zero_trust_access_application"
ACCESS_POLICY = "cloudflare_zero_trust_access_policy"
# Each decision a non-production Access policy may make, and the one kind of include rule it may hold: named
# people's emails, or a service token.
ACCESS_DECISIONS = {"allow": "email", "non_identity": "service_token"}


def present_keys(value):
    return {key for key, item in value.items() if item is not None} if isinstance(value, dict) else None


def access_policy_rules(values, plan):
    """An account policy that allows only listed emails, or only service tokens, never anyone or any token."""
    kind = ACCESS_DECISIONS.get(values.get("decision"))
    include = values.get("include")
    return kind is not None and set_to_variable(values, "account_id", plan, "cloudflare_account_id") and (
        isinstance(include, list) and include and all(present_keys(rule) == {kind} for rule in include)
    )


def configured_references(plan, address, field):
    """The references of one field's configuration expression, or None when the resource isn't configured, as
    for a resource the plan deletes."""
    from reviewed_plan import configured_expressions

    expressions = configured_expressions(plan, address or "")
    if expressions is None:
        return None
    return set((expressions.get(field) or {}).get("references") or [])


def root_changes(plan, resource_type):
    return [item for item in plan.get("resource_changes", [])
            if item.get("type") == resource_type and item.get("mode") == "managed" and not item.get("module_address")]


def change_sides(item):
    change = item["change"]
    return [values for values in (change.get("before"), change.get("after")) if values is not None]


def application_policies(values, plan, address):
    """The application uses only policies this stack declares, each by reference, and each with allowed rules."""
    references = configured_references(plan, address, "policies")
    if references is None:
        return True
    pattern = re.compile(rf"({ACCESS_POLICY}\.[a-zA-Z_][a-zA-Z0-9_-]*)\.id")
    matches = [match for match in map(pattern.fullmatch, references) if match]
    named = {match[1] for match in matches}
    policies = values.get("policies")
    if not (
        matches and not references - named - {match[0] for match in matches}
        and isinstance(policies, list) and len(policies) == len(named)
        and all(present_keys(policy) is not None and present_keys(policy) <= {"id", "precedence"} for policy in policies)
    ):
        return False
    found = {item["address"]: item for item in root_changes(plan, ACCESS_POLICY)}
    return named <= set(found) and all(
        access_policy_rules(side, plan) for name in named for side in change_sides(found[name])
    )


def access_application(values, plan, address=None):
    """A self-hosted application on the configured zone, covering only the non-production host."""
    host = staging_host()
    destinations = values.get("destinations") or []
    return (
        host is not None and values.get("domain") == host and values.get("type") == "self_hosted"
        and values.get("account_id") is None and set_to_variable(values, "zone_id", plan, "cloudflare_zone_id")
        and isinstance(destinations, list) and all(
            isinstance(destination, dict) and destination.get("type") in {None, "public"}
            and isinstance(destination.get("uri"), str)
            and (destination["uri"] == host or destination["uri"].startswith(host + "/"))
            for destination in destinations
        )
        and set(values.get("self_hosted_domains") or []) <= {host}
        and application_policies(values, plan, address)
    )


def access_policy(values, plan, address=None):
    """An allowed policy, attached only to the non-production host's application."""
    if not access_policy_rules(values, plan):
        return False
    if configured_references(plan, address, "name") is None:
        return True
    users = [item for item in root_changes(plan, ACCESS_APPLICATION)
             if f"{address}.id" in (configured_references(plan, item["address"], "policies") or set())]
    return bool(users) and all(
        access_application(side, plan, item["address"]) for item in users for side in change_sides(item)
    )


HOSTING_OWNED = (
    Owned("cloudflare_pages_project", lambda values, plan, address: pages_project(values.get("name"))),
    Owned("cloudflare_pages_domain", pages_domain),
    # The website hosts, www and the apex: a CNAME to the Pages project, or the redirect-only placeholder A.
    Owned("cloudflare_dns_record", website_record),
    Owned("cloudflare_dns_record", staging_record),
    Owned("cloudflare_ruleset", lambda values, plan, address: (
        values.get("kind") == "zone" and values.get("phase") == "http_request_dynamic_redirect"
        and set_to_variable(values, "zone_id", plan, "cloudflare_zone_id")
    )),
    Owned("github_repository_environment", website_environment),
    Owned("github_repository_environment_deployment_policy", website_environment),
    # The deploy secrets. RM's control plane creates the deploy token, and the stack sets its secret from the
    # token sealed for the production environment, so the stack owns no Cloudflare token.
    Owned("github_actions_environment_secret", website_environment),
    # The non-production deployment's zone-level Access gate. Cloudflare keeps reusable policies on the account,
    # so a policy is owned only when the gate is the one application using it.
    Owned(ACCESS_APPLICATION, access_application),
    Owned(ACCESS_POLICY, access_policy),
    Owned("cloudflare_zero_trust_access_service_token", lambda values, plan, address: (
        staging_host() is not None and values.get("account_id") is None
        and set_to_variable(values, "zone_id", plan, "cloudflare_zone_id")
    )),
)


# A field whose value is unknown until apply because the configuration sets it to one attribute of a resource
# this plan creates, or with `many`, to that attribute of one or more such resources. `target` picks the exact
# resource by its planned values.
UnknownBinding = namedtuple(
    "UnknownBinding", "type provider target field source_type source_attribute many", defaults=(False,),
)
CLOUDFLARE_PROVIDER = "registry.opentofu.org/cloudflare/cloudflare"

HOSTING_UNKNOWN_BINDINGS = (
    # The Pages project's pages.dev hostname, which the website host's CNAME points at.
    UnknownBinding(
        "cloudflare_dns_record", CLOUDFLARE_PROVIDER,
        lambda values: values.get("type") == "CNAME" and (
            values.get("name") in zone_hosts("www") or values.get("name") == staging_host()
        ),
        "content", "cloudflare_pages_project", "subdomain",
    ),
    # The service token a new service-auth policy lets in.
    UnknownBinding(
        ACCESS_POLICY, CLOUDFLARE_PROVIDER, lambda values: values.get("decision") == "non_identity",
        "include", "cloudflare_zero_trust_access_service_token", "id",
    ),
    # The new policies the Access application applies.
    UnknownBinding(
        ACCESS_APPLICATION, CLOUDFLARE_PROVIDER, lambda values: True, "policies", ACCESS_POLICY, "id", many=True,
    ),
    # The new service token's credentials, each in its own secret of the non-production environment, where the
    # website's CI reads them to reach the site through Access.
    *(UnknownBinding(
        "github_actions_environment_secret", "registry.opentofu.org/integrations/github",
        lambda values, name=name: values.get("secret_name") == name and staging_environment(values),
        "value", "cloudflare_zero_trust_access_service_token", attribute,
    ) for attribute, name in ACCESS_CREDENTIAL_SECRETS.items()),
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
    # Unknown values: the profile-specific reference bindings.
    "unknown_bindings",
])

PROFILES = {
    "cloudflare-zone": StackProfile(
        owned=ZONE_OWNED, risk_policy="delete", resource_risk_policy=None,
        apply_policies={"routine", "delete"}, manual_apply=True, manual_delete_block=None,
        unsupported_apply=UNSUPPORTED_APPLY,
        block_reason=None, delete_notice="This plan requires explicit confirmation for the high-impact changes.",
        renderers=ZONE_RENDERERS, renders_replacements=False,
        table_type="cloudflare_dns_record", table_fields=FIELDS, no_changes="No DNS changes.",
        unknown_bindings=(),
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
        unknown_bindings=(),
    ),
    "website-hosting": StackProfile(
        # Deleting or replacing hosting resources needs the delete opt-in, which only the automatic apply after a
        # merge checks. Rotating the deploy token is a new sealed value for its secret, an in-place update.
        owned=HOSTING_OWNED, risk_policy="delete", resource_risk_policy=None,
        apply_policies={"routine", "delete"}, manual_apply=True, manual_delete_block=(
            "Website hosting deletes and replacements apply only after a merge with the preview's delete opt-in."
        ),
        unsupported_apply=UNSUPPORTED_APPLY,
        block_reason=HOSTING_APPLY_BLOCK, delete_notice=(
            "This plan deletes or replaces website hosting resources. "
            "It requires the exact delete opt-in in the matching PR."
        ),
        renderers=HOSTING_RENDERERS, renders_replacements=True,
        table_type="cloudflare_dns_record", table_fields=FIELDS, no_changes="No website hosting changes.",
        unknown_bindings=HOSTING_UNKNOWN_BINDINGS,
    ),
}


GENERIC = StackProfile(
    owned=None, risk_policy="delete", resource_risk_policy=None,
    apply_policies={"routine", "delete"}, manual_apply=True, manual_delete_block=None,
    unsupported_apply=UNSUPPORTED_APPLY, block_reason=None,
    delete_notice="This plan requires explicit confirmation for the high-impact changes.",
    renderers={}, renders_replacements=False, table_type=None, table_fields=(), no_changes="No changes.",
    unknown_bindings=(),
)


def profile_settings(profile):
    """Resolve layout and apply rules after credential registration."""
    return PROFILES.get(profile, GENERIC)


def owns(profile, plan, resource):
    """Whether the profile owns every side of a resource change: the before values of what it deletes or
    updates, and the planned values of what it creates or updates."""
    owned = profile_settings(profile).owned
    if owned is None:
        return True
    change = resource["change"]
    sides = [values for values in (change.get("before"), change.get("after")) if values is not None]
    return bool(sides) and all(
        isinstance(values, dict) and any(
            entry.type == resource.get("type") and entry.owns(values, plan, resource.get("address")) for entry in owned
        )
        for values in sides
    )
