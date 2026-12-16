"""Generate a client infrastructure repository from a client manifest.

    python3 scripts/client_repository.py --manifest PATH --tag TAG --output DIR [--website]

The repository calls the platform's reusable workflows at TAG, a release tag such as v0.5.0 or a commit SHA. It holds
the stack registry, the client configuration, a README and AGENTS.md, `.gitignore`, `.editorconfig`, a Dependabot
configuration that bumps the platform tag, the four caller workflows, a credential-free PR validation workflow with
its Stack guards check (`tests/test_stack_guards.py`), and the zone, GitHub repositories and organization stacks.
`--website` adds the website hosting stack, with the non-production site behind Cloudflare Access when the manifest
has `website_staging`. DIR must not exist yet, or be empty.

Every name comes from the manifest, through `client_manifest.resolve()`. The files are the templates in
`scripts/client_template/`, where `{{name}}` stands for a value below and a `{{domain}}` path part for the domain.
examples/client is this script's output for examples/client-manifest.json at the release tag.
"""

import argparse
from collections import namedtuple
import json
from pathlib import Path
import re
import sys

import client_manifest

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = Path(__file__).resolve().with_name("client_template")
# The provider lock entries the stacks copy theirs from, for the provider versions the templates pin.
PROVIDER_LOCKS = "providers.lock.hcl"
LOCK_HEADER = '# This file is maintained automatically by "tofu init".\n# Manual edits may be lost in future updates.\n'
PLACEHOLDER = re.compile(r"\{\{([a-z_]+)\}\}")
TAG = re.compile(r"v\d+\.\d+\.\d+|[0-9a-f]{40}")

ZONE_ROOT = "stacks/cloudflare/zone/{{domain}}"
WEBSITE_ROOT = "stacks/website/{{domain}}"
# A `{{name}}` in a stack's ID or identity is a value; `{{domain_id}}` is the domain with each dot as a hyphen.
Stack = namedtuple("Stack", "stack_id root identity profile manages")
STACKS = tuple(Stack(*stack) for stack in (
    ("{{domain_label}}-zone", ZONE_ROOT, "cloudflare-zone-{{domain_id}}", "cloudflare-zone",
     "The zone's DNSSEC and TLS settings{{zone_email}}."),
    ("github-repositories", "stacks/github/repositories", "github-repositories", "github-repositories",
     "This repository's settings."),
    ("github-organization", "stacks/github/organization", "github-organization", "github-repositories",
     "The organization's settings and new-repository defaults."),
    ("{{domain_label}}-website", WEBSITE_ROOT, "website-hosting-{{domain_id}}", "website-hosting",
     "The Cloudflare Pages project `{{pages_project}}`, its `www` and apex records, the apex redirect, and the "
     "sealed deploy token secret in `{{website_repository}}`'s `production` environment{{staging_manages}}."),
))
EMAIL_RECORDS = f"{ZONE_ROOT}/email.tf"
STAGING = f"{WEBSITE_ROOT}/staging.tf"


class GeneratorError(Exception):
    pass


def render(text, values):
    def value(match):
        if match[1] not in values:
            raise GeneratorError(f"The templates use an unknown value {{{{{match[1]}}}}}.")
        return values[match[1]]
    return PLACEHOLDER.sub(value, text)


def _values(resolved, tag, website):
    domain = resolved["domain"]
    values = {
        "tag": tag,
        "opentofu_version": (ROOT / ".opentofu-version").read_text().strip(),
        "display_name": resolved["display_name"],
        "organization": resolved["organization"],
        "domain": domain,
        "domain_label": domain.split(".")[0],
        "domain_id": domain.replace(".", "-"),
        "state_bucket": resolved["state_bucket"],
        "pages_project": resolved["pages_project"],
        "website_repository": client_manifest.website_repository(resolved),
        "website_full_name": f"{resolved['organization']}/{client_manifest.website_repository(resolved)}",
        "infrastructure_repository": resolved["infrastructure_repository"],
        "zone_email": "" if resolved["email_on_domain"] else ", and the records that refuse email",
        "website_summary": ", with the website's hosting" if website else "",
        "staging_manages": "",
    }
    staging = resolved.get("website_staging") if website else None
    if staging:
        values.update(staging_host=staging["host"], staging_pages_project=staging["pages_project"],
                      staging_environment=staging["environment"], staging_branch=staging["branch"])
        values["staging_manages"] = render(
            "; and the non-production project `{{staging_pages_project}}` on `{{staging_host}}.{{domain}}`, its "
            "`{{staging_environment}}` environment and the Cloudflare Access gate in front of it", values)
    values["email_decision"] = render(
        "`{{domain}}` uses email. The zone stack doesn't manage email records yet, so the mail provider's records "
        "stay outside OpenTofu." if resolved["email_on_domain"] else
        "`{{domain}}` sends and receives no email. The zone publishes a null MX record, SPF `-all` and DMARC "
        "`p=reject`, so nobody can send mail as the domain.", values)
    values["website_decisions"] = render(
        "- **Website:** `www.{{domain}}` is canonical and the bare domain redirects to it. The site deploys from "
        "`{{website_repository}}` to the Cloudflare Pages project `{{pages_project}}`, with a Pages Write token "
        "RM's control plane creates. This repository holds only the token sealed with the `production` "
        "environment's public key, and the **Stack guards** check refuses a plain value, `ignore_changes` on the "
        "secret, or a Cloudflare token in this repository. Rotate the token by sealing the new one and replacing "
        "the ciphertext and its key ID in a reviewed PR.\n" if website else "", values)
    if staging:
        values["website_decisions"] += render(
            "- **Non-production website:** `{{staging_host}}.{{domain}}` serves the Pages project "
            "`{{staging_pages_project}}`, deployed from the `{{staging_branch}}` branch through the "
            "`{{staging_environment}}` environment, with the same deploy token sealed for that environment. "
            "Zone-level Cloudflare Access lets in only the emails in `TF_VAR_access_emails`, a sensitive list in both "
            "1Password Environments, and the stack's service token. The Plan and Deploy tokens need Access "
            "permissions for this; see the platform README. Access doesn't cover the project's `pages.dev` "
            "address.\n", values)
    return values


def _stacks(website):
    return [stack for stack in STACKS if website or stack.root != WEBSITE_ROOT]


def _lock(stack_files, locks):
    """The lock file for a stack: the provider entries its versions.tf requires, in the order tofu writes them."""
    sources = set(re.findall(r'source\s*=\s*"([^"]+)"', stack_files))
    entries = [entry for address, entry in locks if address.split("/", 1)[1] in sources]
    if len(entries) != len(sources):
        raise GeneratorError("A stack requires a provider the template lock file doesn't pin.")
    return LOCK_HEADER + "".join(f"\n{entry}" for entry in entries)


def generate(resolved, tag, website=False):
    """The client repository for a resolved manifest, as {relative path: text}."""
    if not TAG.fullmatch(tag):
        raise GeneratorError(f"The platform tag must be a release tag such as v0.5.0, or a commit SHA: {tag!r}.")
    staging = resolved.get("website_staging")
    if staging and not website:
        raise GeneratorError("The manifest's website_staging is part of the website hosting stack: add --website.")
    values = _values(resolved, tag, website)
    lock_text = (TEMPLATES / PROVIDER_LOCKS).read_text()
    values["github_provider_version"] = re.search(
        r'^provider "registry\.opentofu\.org/integrations/github" \{\n  version += "([^"]+)"', lock_text, re.M)[1]
    stacks = _stacks(website)
    roots = {stack.root for stack in stacks}
    files = {}
    for template in sorted(TEMPLATES.rglob("*")):
        relative = template.relative_to(TEMPLATES).as_posix()
        if template.is_dir() or relative == PROVIDER_LOCKS:
            continue
        if relative.startswith("stacks/") and not any(relative.startswith(f"{root}/") for root in roots):
            continue
        if relative == EMAIL_RECORDS and resolved["email_on_domain"]:
            continue
        if relative == STAGING and not staging:
            continue
        files[render(relative, values)] = template.read_text()
    locks = re.findall(r'^(provider "registry\.opentofu\.org/([^"]+)" \{\n.*?^\}\n)', lock_text, re.M | re.S)
    locks = [(f"registry.opentofu.org/{address}", entry) for entry, address in locks]
    rows = []
    registry = {}
    for stack_id, root, identity, profile, manages in stacks:
        stack_id, root, identity = (render(value, values) for value in (stack_id, root, identity))
        registry[stack_id] = {"root": root, "state_identity": identity, "credential_profile": profile}
        rows.append(f"| `{stack_id}` | `{root}` | `{profile}` | {render(manages, values)} |")
        configuration = "".join(text for path, text in files.items() if path.startswith(f"{root}/"))
        files[f"{root}/.terraform.lock.hcl"] = _lock(configuration, locks)
    values["stack_rows"] = "\n".join(rows)
    files = {path: render(text, values) for path, text in files.items()}
    files["opentofu-stacks.json"] = json.dumps(registry, indent=2) + "\n"
    config = {"zone": resolved["domain"]}
    if website:
        config["website"] = {"repository": values["website_repository"], "pages_project": resolved["pages_project"]}
        if staging:
            config["website"]["staging"] = {key: staging[key] for key in ("pages_project", "environment", "host")}
    files["opentofu-client.json"] = json.dumps(config, indent=2) + "\n"
    files[".opentofu-version"] = values["opentofu_version"] + "\n"
    return dict(sorted(files.items()))


def write(files, output):
    """Write the generated files into output, which must not exist yet or be empty."""
    output = Path(output)
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise GeneratorError(f"{output} already exists and isn't an empty directory.")
    for relative, text in files.items():
        path = output / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--manifest", required=True, help="the client manifest")
    parser.add_argument("--tag", required=True, help="the platform release tag the callers pin, such as v0.5.0")
    parser.add_argument("--output", required=True, help="the new repository's directory")
    parser.add_argument("--website", action="store_true", help="add the website hosting stack")
    args = parser.parse_args(argv)
    try:
        write(generate(client_manifest.load(args.manifest), args.tag, website=args.website), args.output)
    except (client_manifest.ManifestError, GeneratorError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
