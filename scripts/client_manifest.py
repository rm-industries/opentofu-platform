"""The client manifest: the one JSON file that decides every name a client uses.

The manifest lives in the operator's private infrastructure repository. This module is its schema, its validator,
the naming defaults and the naming check, and it is the only place the defaults are defined. Everything else (the
bootstrap wizard, the onboarding skills) reads names through `resolve()`.

    python3 scripts/client_manifest.py validate PATH        schema errors, every one; exit 1 if any
    python3 scripts/client_manifest.py check-names PATH     naming-convention violations, every one; exit 1 if any
    python3 scripts/client_manifest.py resolve PATH         the manifest with every default filled in, as JSON
    python3 scripts/client_manifest.py get PATH KEY         one resolved value, such as onepassword.vault
    python3 scripts/client_manifest.py zone-id PATH         the zone ID; exit 1 while the domain isn't bought yet
    python3 scripts/client_manifest.py authorization PATH [--require]
        prints "recorded" or "missing". A missing agreement is a warning (exit 0) unless --require is given,
        when it is refused (exit 1): onboarding phases warn, and handover requires it.
"""

import argparse
import collections
import datetime
import json
import re
import sys
import unicodedata

ROLES = ("plan", "deploy")
ROLE_TITLES = {"plan": "Plan", "deploy": "Deploy"}
MISSING = "missing"

# Every category 1Password's item JSON accepts.
ONEPASSWORD_CATEGORIES = frozenset((
    "API_CREDENTIAL", "BANK_ACCOUNT", "CREDIT_CARD", "CRYPTO_WALLET", "DATABASE", "DOCUMENT", "DRIVER_LICENSE",
    "EMAIL_ACCOUNT", "IDENTITY", "LOGIN", "MEDICAL_RECORD", "MEMBERSHIP", "OUTDOOR_LICENSE", "PASSPORT", "PASSWORD",
    "REWARD_PROGRAM", "SECURE_NOTE", "SERVER", "SOCIAL_SECURITY_NUMBER", "SOFTWARE_LICENSE", "SSH_KEY",
    "WIRELESS_ROUTER",
))

REQUIRED = ("code", "display_name", "organization", "domain", "email_on_domain", "authorization")
TOP_LEVEL = REQUIRED + (
    "zone_id", "onepassword", "github_apps", "state_bucket", "pages_project", "infrastructure_repository",
    "cloudflare_tokens", "quicken_customer", "website_staging",
)
# The Cloudflare API tokens the bootstrap creates: the R2 state token and the read and write tokens.
TOKEN_KEYS = ("state", "read", "write", "website")
ONEPASSWORD_KEYS = ("vault", "environments", "service_accounts", "items", "item_categories")
AUTHORIZATION_KEYS = ("approver", "date", "scope", "agreement_link")

# GitHub caps App names at 34 characters.
APP_NAME_LIMIT = 34
CODE = re.compile(r"[A-Z][A-Z0-9]{1,7}")
ORGANIZATION = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}")
DOMAIN = re.compile(r"(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
ZONE_ID = re.compile(r"[0-9a-f]{32}")
# R2 bucket names.
BUCKET = re.compile(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")
# Cloudflare Pages project names.
PAGES_PROJECT = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,56}[a-z0-9])?")
# One DNS label: the non-production website's host is <host>.<domain>.
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# GitHub environment names.
ENVIRONMENT = re.compile(r"[A-Za-z0-9._-]{1,255}")
# Git branch names: no leading - or /, no .., no spaces or ref-syntax characters.
BRANCH = re.compile(r"(?![-/])(?!.*\.\.)(?!.*//)[A-Za-z0-9._/-]{1,255}(?<![./])")
STAGING_KEYS = ("host", "pages_project", "environment", "branch")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
REPOSITORY = re.compile(r"(?!\.\.?$)[A-Za-z0-9._-]{1,100}")

HYPHEN = "-"
# Characters that are not dash punctuation (Unicode Pd) but look like a dash.
DASH_LOOK_ALIKES = frozenset("\u00ad\u02d7\u2043\u207b\u208b\u2212\u2796")


def _is_dash(character):
    return unicodedata.category(character) == "Pd" or character in DASH_LOOK_ALIKES


def _split(title, dash):
    """The parts of a title separated by ' <dash> ', or None if any part holds any dash at all."""
    parts = title.split(f" {dash} ")
    if any(not part or part.strip() != part or any(_is_dash(c) for c in part) for part in parts):
        return None
    return parts



def _coded_rule(title, names, _):
    parts = _split(title, HYPHEN)
    if not parts or len(parts) != 3 or parts[1] != names.code:
        return f"must be '<Subject> - {names.code} - <Purpose>', with ASCII hyphens only"


def _service_account_title(names, role):
    return f"Service Account Auth Token: {names.service_accounts[role]}"


def _service_account_rule(title, names, role):
    expected = _service_account_title(names, role)
    if title != expected:
        return f"must be 1Password's own title, {expected!r}"


def _app_title(names, role):
    return f"GitHub App - {names.apps[role]}"


def _app_rule(title, names, role):
    expected = _app_title(names, role)
    parts = _split(title, HYPHEN)
    if title != expected or not parts or len(parts) != 2:
        return f"must be the SECURE_NOTE title {expected!r}, with one ASCII hyphen and no other dash"


# The names an item's default title and rule draw on.
_Names = collections.namedtuple("_Names", "code apps service_accounts")
# What each kind of 1Password item follows: its default title, its naming rule (a problem, or None) and its
# category. The defaults and rules take the item's argument from ITEMS: a purpose or a role.
ItemKind = collections.namedtuple("ItemKind", "default rule category")
ITEM_KINDS = {
    "machine credential": ItemKind(lambda names, purpose: f"Cloudflare - {names.code} - OpenTofu {purpose}",
                                   _coded_rule, "API_CREDENTIAL"),
    "passphrase": ItemKind(lambda names, _: f"OpenTofu - {names.code} - State Encryption", _coded_rule, "PASSWORD"),
    # 1Password creates these items itself, with its own title.
    "service-account token": ItemKind(_service_account_title, _service_account_rule, "API_CREDENTIAL"),
    "GitHub App": ItemKind(_app_title, _app_rule, "SECURE_NOTE"),
}
# Every canonical 1Password item: its key -> (kind, argument).
ITEMS = {
    "r2-state": ("machine credential", "State"),
    "cloudflare-read": ("machine credential", "Plan"),
    "cloudflare-write": ("machine credential", "Deploy"),
    "passphrase": ("passphrase", None),
    "plan-service-account": ("service-account token", "plan"),
    "deploy-service-account": ("service-account token", "deploy"),
    "plan-app": ("GitHub App", "plan"),
    "deploy-app": ("GitHub App", "deploy"),
}
ITEM_KEYS = tuple(ITEMS)


def _kind(key):
    kind, argument = ITEMS[key]
    return ITEM_KINDS[kind], argument


class ManifestError(Exception):
    pass


CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _text(value):
    return isinstance(value, str) and value.strip() == value and value != "" and not CONTROL.search(value)


def _check_text(errors, path, value, what="non-empty text"):
    if isinstance(value, str) and CONTROL.search(value):
        errors.append(f"{path}: must not contain control characters")
    elif not _text(value):
        errors.append(f"{path}: must be {what}")


def _check_names(errors, path, value, keys=ROLES):
    """A map of names, by default {plan, deploy}."""
    if not isinstance(value, dict):
        errors.append(f"{path}: must be an object with {', '.join(keys[:-1])} and {keys[-1]}")
        return
    for key in sorted(set(value) - set(keys)):
        errors.append(f"{path}.{key}: unknown field")
    for key in keys:
        if key in value:
            _check_text(errors, f"{path}.{key}", value[key], "a non-empty name")


def _check_authorization(errors, value):
    if value == MISSING:
        return
    if not isinstance(value, dict):
        errors.append(f'authorization: must be "{MISSING}" or an object with {", ".join(AUTHORIZATION_KEYS)}')
        return
    for key in sorted(set(value) - set(AUTHORIZATION_KEYS)):
        errors.append(f"authorization.{key}: unknown field")
    for key in AUTHORIZATION_KEYS:
        if key not in value:
            errors.append(f"authorization.{key}: required")
        else:
            _check_text(errors, f"authorization.{key}", value[key])
    date = value.get("date")
    if _text(date):
        try:
            if not DATE.fullmatch(date):
                raise ValueError
            datetime.date.fromisoformat(date)
        except ValueError:
            errors.append("authorization.date: must be a date, YYYY-MM-DD")
    link = value.get("agreement_link")
    if _text(link) and not re.fullmatch(r"https://[^\s/]+/\S*", link):
        errors.append("authorization.agreement_link: must be an https:// link")


# Optional fields a resolved manifest writes as null while they are unset: the zone until the domain is bought, and
# the Quicken customer. Null means the same as leaving the field out.
NULLABLE = ("zone_id", "quicken_customer", "website_staging")


def _check_pattern(errors, manifest, key, pattern, description):
    if key in manifest and not (isinstance(manifest[key], str) and pattern.fullmatch(manifest[key])):
        errors.append(f"{key}: must be {description}")


def _check_staging(errors, manifest):
    staging = manifest["website_staging"]
    if not isinstance(staging, dict):
        errors.append("website_staging: must be an object")
        return
    for key in sorted(set(staging) - set(STAGING_KEYS)):
        errors.append(f"website_staging.{key}: unknown field")
    if "host" not in staging:
        errors.append("website_staging.host: required")
    elif not (isinstance(staging["host"], str) and HOST_LABEL.fullmatch(staging["host"]) and staging["host"] != "www"):
        errors.append("website_staging.host: must be one DNS label other than www, such as dev")
    if "pages_project" in staging:
        project = staging["pages_project"]
        if not (isinstance(project, str) and PAGES_PROJECT.fullmatch(project)):
            errors.append("website_staging.pages_project: must be a Cloudflare Pages project name "
                          "(1 to 58 of a-z, 0-9 and -)")
        elif project == manifest.get("pages_project", manifest.get("organization")):
            errors.append("website_staging.pages_project: must differ from pages_project")
    if "environment" in staging and not (
        isinstance(staging["environment"], str) and ENVIRONMENT.fullmatch(staging["environment"])
        and staging["environment"] != "production"
    ):
        errors.append("website_staging.environment: must be a GitHub environment name other than production")
    if "branch" in staging and not (
        isinstance(staging["branch"], str) and BRANCH.fullmatch(staging["branch"]) and staging["branch"] != "main"
    ):
        errors.append("website_staging.branch: must be a Git branch name other than main")


def _resolve_staging(manifest, pages_project):
    """The non-production website: its host, its Pages project (default `<pages_project>-<host>`), its GitHub
    environment (default the host) and the only branch it deploys from (default the host), or None."""
    staging = manifest.get("website_staging")
    if staging is None:
        return None
    return {
        "host": staging["host"],
        "pages_project": staging.get("pages_project", f"{pages_project}-{staging['host']}"),
        "environment": staging.get("environment", staging["host"]),
        "branch": staging.get("branch", staging["host"]),
    }


def validate(manifest):
    """Every schema error in a manifest, as "field: problem" strings. An empty list means it is valid."""
    if not isinstance(manifest, dict):
        return ["the manifest must be a JSON object"]
    manifest = {key: value for key, value in manifest.items() if not (key in NULLABLE and value is None)}
    errors = []
    for key in sorted(set(manifest) - set(TOP_LEVEL)):
        errors.append(f"{key}: unknown field")
    for key in REQUIRED:
        if key not in manifest:
            errors.append(f"{key}: required")
    _check_pattern(errors, manifest, "code", CODE, "2 to 8 upper-case letters and digits, starting with a letter")
    if "display_name" in manifest:
        _check_text(errors, "display_name", manifest["display_name"])
    _check_pattern(errors, manifest, "organization", ORGANIZATION, "a GitHub organization name")
    _check_pattern(errors, manifest, "domain", DOMAIN, "a lower-case domain name, such as example.com")
    _check_pattern(errors, manifest, "zone_id", ZONE_ID, "a Cloudflare zone ID (32 hex characters)")
    if "email_on_domain" in manifest and not isinstance(manifest["email_on_domain"], bool):
        errors.append("email_on_domain: must be true or false")
    _check_pattern(errors, manifest, "state_bucket", BUCKET, "an R2 bucket name (3 to 63 of a-z, 0-9 and -)")
    _check_pattern(errors, manifest, "pages_project", PAGES_PROJECT,
                   "a Cloudflare Pages project name (1 to 58 of a-z, 0-9 and -)")
    _check_pattern(errors, manifest, "infrastructure_repository", REPOSITORY,
                   "a GitHub repository name (1 to 100 of A-Z, a-z, 0-9, ., _ and -)")
    if "cloudflare_tokens" in manifest:
        _check_names(errors, "cloudflare_tokens", manifest["cloudflare_tokens"], TOKEN_KEYS)
    if "quicken_customer" in manifest:
        _check_text(errors, "quicken_customer", manifest["quicken_customer"])
    if "website_staging" in manifest:
        _check_staging(errors, manifest)
    if "authorization" in manifest:
        _check_authorization(errors, manifest["authorization"])
    if "github_apps" in manifest:
        _check_names(errors, "github_apps", manifest["github_apps"])
    onepassword = manifest.get("onepassword", {})
    if not isinstance(onepassword, dict):
        errors.append("onepassword: must be an object")
        onepassword = {}
    for key in sorted(set(onepassword) - set(ONEPASSWORD_KEYS)):
        errors.append(f"onepassword.{key}: unknown field")
    if "vault" in onepassword:
        _check_text(errors, "onepassword.vault", onepassword["vault"], "a non-empty name")
    for key in ("environments", "service_accounts"):
        if key in onepassword:
            _check_names(errors, f"onepassword.{key}", onepassword[key])
    items = onepassword.get("items", {})
    if not isinstance(items, dict):
        errors.append("onepassword.items: must be an object")
        items = {}
    for key in sorted(set(items) - set(ITEM_KEYS)):
        errors.append(f"onepassword.items.{key}: unknown item")
    for key in ITEM_KEYS:
        if key in items:
            _check_text(errors, f"onepassword.items.{key}", items[key], "a non-empty title")
    categories = onepassword.get("item_categories", {})
    if not isinstance(categories, dict):
        errors.append("onepassword.item_categories: must be an object")
        categories = {}
    for key in sorted(set(categories) - set(ITEM_KEYS)):
        errors.append(f"onepassword.item_categories.{key}: unknown item")
    for key in ITEM_KEYS:
        if key in categories and categories[key] not in ONEPASSWORD_CATEGORIES:
            errors.append(f"onepassword.item_categories.{key}: must be a 1Password item category, "
                          "such as API_CREDENTIAL")
    if errors:
        return errors
    # Checks on the resolved names, which only make sense once the fields above are well formed.
    resolved = _resolve(manifest)
    for role in ROLES:
        name = resolved["github_apps"][role]
        if len(name) > APP_NAME_LIMIT:
            errors.append(f"github_apps.{role}: {name!r} is longer than GitHub's {APP_NAME_LIMIT}-character limit")
    titles = {}
    for key, title in resolved["onepassword"]["items"].items():
        titles.setdefault(title, []).append(key)
    for title, keys in sorted(titles.items()):
        if len(keys) > 1:
            errors.append(f"onepassword.items: {', '.join(keys)} share the title {title!r}")
    staging = resolved["website_staging"]
    if staging is not None and not PAGES_PROJECT.fullmatch(staging["pages_project"]):
        errors.append(f"website_staging.pages_project: the default {staging['pages_project']!r} is longer than a "
                      "Cloudflare Pages project name may be; set one")
    environments = resolved["onepassword"]["environments"]
    if environments["plan"] == environments["deploy"]:
        errors.append("onepassword.environments: plan and deploy must differ")
    return errors


def _resolve(manifest):
    code = manifest["code"]
    organization = manifest["organization"]
    onepassword = manifest.get("onepassword", {})
    apps = {role: f"{code} OpenTofu {ROLE_TITLES[role]}" for role in ROLES}
    apps.update(manifest.get("github_apps", {}))
    environments = {role: f"{code} CI - {ROLE_TITLES[role]}" for role in ROLES}
    environments.update(onepassword.get("environments", {}))
    service_accounts = {role: f"{code} OpenTofu {ROLE_TITLES[role]}" for role in ROLES}
    service_accounts.update(onepassword.get("service_accounts", {}))
    tokens = {key: f"{code} OpenTofu {key}" for key in ("state", "read", "write")}
    tokens["website"] = f"{manifest['organization']} website Pages deploy"
    tokens.update(manifest.get("cloudflare_tokens", {}))
    names = _Names(code, apps, service_accounts)
    items = {}
    for key in ITEM_KEYS:
        kind, argument = _kind(key)
        items[key] = kind.default(names, argument)
    items.update(onepassword.get("items", {}))
    resolved = {
        "code": code,
        "display_name": manifest["display_name"],
        "organization": organization,
        "domain": manifest["domain"],
        "zone_id": manifest.get("zone_id"),
        "email_on_domain": manifest["email_on_domain"],
        "onepassword": {
            "vault": onepassword.get("vault", manifest["display_name"]),
            "environments": environments,
            "service_accounts": service_accounts,
            "items": {key: items[key] for key in ITEM_KEYS},
            "item_categories": {key: onepassword.get("item_categories", {}).get(key, _kind(key)[0].category)
                                for key in ITEM_KEYS},
        },
        "github_apps": apps,
        "state_bucket": manifest.get("state_bucket", f"{organization}-opentofu-state"),
        "pages_project": manifest.get("pages_project", organization),
        "infrastructure_repository": manifest.get("infrastructure_repository", "infrastructure"),
        "cloudflare_tokens": tokens,
        "authorization": manifest["authorization"],
        "quicken_customer": manifest.get("quicken_customer"),
        "website_staging": _resolve_staging(manifest, manifest.get("pages_project", organization)),
    }
    return resolved


def resolve(manifest):
    """The manifest with every default filled in. Raises ManifestError listing every schema error.

    A resolved manifest resolves to itself, including before the domain is bought, when its zone_id is null."""
    errors = validate(manifest)
    if errors:
        raise ManifestError("The client manifest is invalid:\n" + "\n".join(f"  - {e}" for e in errors))
    return _resolve({key: value for key, value in manifest.items() if not (key in NULLABLE and value is None)})


def check_names(resolved):
    """Every naming-convention violation in a resolved manifest, as "field: problem" strings.

    - Every name and title is split on ASCII ' - ' only.
    - Environments are '<CODE> CI - <Role>'; machine credentials and the passphrase are
      '<Subject> - <CODE> - <Purpose>'.
    - Service-account tokens keep 1Password's own title, 'Service Account Auth Token: <service account>'.
    - GitHub App credentials are SECURE_NOTE items titled 'GitHub App - <App name>'.

    No part may hold a hyphen, en dash, em dash, minus sign or any other character that looks like a dash.
    """
    code = resolved["code"]
    onepassword = resolved["onepassword"]
    items = onepassword["items"]
    violations = []
    for role in ROLES:
        name = onepassword["environments"][role]
        parts = _split(name, HYPHEN)
        if not parts or len(parts) != 2 or parts[0] != f"{code} CI":
            violations.append(f"onepassword.environments.{role}: {name!r} is a machine name: "
                              f"write it '{code} CI - <Role>' with an ASCII hyphen only")
    names = _Names(code, resolved["github_apps"], onepassword["service_accounts"])
    for key in ITEM_KEYS:
        kind, argument = _kind(key)
        problem = kind.rule(items[key], names, argument)
        if problem:
            violations.append(f"onepassword.items.{key}: {items[key]!r} {problem}")
    for key in ITEM_KEYS:
        kind, _ = _kind(key)
        category = onepassword["item_categories"][key]
        if category != kind.category:
            violations.append(f"onepassword.item_categories.{key}: {category!r} must be {kind.category}")
    return violations


def load(path):
    """Read, validate and resolve the manifest at path."""
    return resolve(_read(path))


def _read(path):
    try:
        with open(path, encoding="utf-8") as source:
            return json.load(source)
    except OSError as error:
        raise ManifestError(f"Can't read the client manifest {path}: {error.strerror}")
    except ValueError as error:
        raise ManifestError(f"The client manifest {path} is not valid JSON: {error}")


def environment(resolved, role):
    """The role's 1Password Environment."""
    return resolved["onepassword"]["environments"][role]


def service_account(resolved, role):
    return resolved["onepassword"]["service_accounts"][role]


def app_name(resolved, role):
    return resolved["github_apps"][role]


def repository(resolved):
    """The infrastructure repository as OWNER/NAME."""
    return f"{resolved['organization']}/{resolved['infrastructure_repository']}"


def website_repository(resolved):
    """The organization's website repository. GitHub serves `<organization>.github.io` as the organization's own
    Pages site, so the name is fixed, not a default."""
    return f"{resolved['organization']}.github.io"


def cloudflare_token(resolved, key):
    return resolved["cloudflare_tokens"][key]


def item_title(resolved, key):
    return resolved["onepassword"]["items"][key]


def item_category(resolved, key):
    return resolved["onepassword"]["item_categories"][key]


def zone_id(resolved):
    """The domain's Cloudflare zone ID. A manifest has none until the domain is bought, so anything scoped to the
    zone calls this and stops with a clear error instead of reading null."""
    if not resolved["zone_id"]:
        raise ManifestError(f"The manifest has no zone_id for {resolved['domain']} yet: buy the domain, then record "
                            "its zone ID in the manifest.")
    return resolved["zone_id"]


def get(resolved, key):
    value = resolved
    for part in key.split("."):
        if not isinstance(value, dict) or part not in value:
            raise ManifestError(f"The manifest has no field {key}.")
        value = value[part]
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "check-names", "resolve", "zone-id"):
        commands.add_parser(name).add_argument("path")
    command = commands.add_parser("get")
    command.add_argument("path")
    command.add_argument("key")
    command = commands.add_parser("authorization")
    command.add_argument("path")
    command.add_argument("--require", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "validate":
            errors = validate(_read(args.path))
            for error in errors:
                print(error)
            return 1 if errors else 0
        resolved = load(args.path)
        if args.command == "resolve":
            print(json.dumps(resolved, indent=2, ensure_ascii=False))
        elif args.command == "check-names":
            violations = check_names(resolved)
            for violation in violations:
                print(violation)
            return 1 if violations else 0
        elif args.command == "authorization":
            if resolved["authorization"] != MISSING:
                print("recorded")
                return 0
            print(MISSING)
            if args.require:
                print("The client's written authorization is missing; refusing to continue.", file=sys.stderr)
                return 1
            print("warning: the client's written authorization is missing.", file=sys.stderr)
        elif args.command == "zone-id":
            print(zone_id(resolved))
        elif args.command == "get":
            value = get(resolved, args.key)
            print(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))
    except ManifestError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
