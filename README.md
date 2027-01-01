# OpenTofu platform

Reusable OpenTofu workflows, policy and modules that RM Industries client infrastructure repositories pin by release tag.

The platform holds the shared CI code that turns a client's OpenTofu plans into reviewed applies:

- stack selection and credential loading for each registered stack (`.github/ci/stacks.py`, `with-stack-credentials.sh`)
- PR previews, merge approval and the post-merge plan (`preview.py`, `merge_approval.py`, `post_merge_plan.py`)
- plan rendering, fingerprinting and the reviewed-plan policy (`scripts/plan_rendering.py`, `plan_fingerprint.py`, `reviewed_plan.py`)
- the stack-profile ownership table (`scripts/stack_profiles.py`)
- adoption imports (`scripts/import-reviewed-resources.sh`)
- the client manifest's schema, defaults and naming check (`scripts/client_manifest.py`) and the bootstrap wizard (`scripts/bootstrap/`)
- the `github-repository` module

Client repositories run this code through the platform's reusable workflows, pinned to a release tag.

## Repository modules

Use `modules/github-repository` for GitHub alone. Set `default_branch_protection = {}` to
require pull requests and block deletion and force pushes on the default branch.
Set `github_actions_checks` inside that object to require named GitHub Actions checks.
Branches must then be up to date unless you set `require_up_to_date = false`.
Omitting protection leaves branch rules unmanaged.

Use `modules/github-repository-with-gitlab` when the root also pins and configures
`gitlabhq/gitlab`. Both paths share the same GitHub resources through relative
symlinks. Fetch the full Git package with a pinned `//modules/...` source and
use a checkout that preserves symlinks. Neither path adds a nested module.

Set `gitlab_backup = { namespace_id = 42 }` to provision a private project and
publish its HTTPS clone URL as the GitHub Actions variable `GITLAB_REPOSITORY_URL`.
The caller supplies the sync workflow and credentials. The project name defaults
to the repository name and its path defaults to the project name. Override
`name` or `path` for an existing destination. Import existing projects and variables
before applying. Set `sync_enabled = false` within the object to retain the
project and override any inherited URL with an empty value. Removing backup
configuration while the project is managed triggers its destruction guard.

## Calling the workflows

The sample client calls four workflows. Scheduled drift reporting is optional. Copy the callers from [`examples/client/.github/workflows`](examples/client/.github/workflows) and keep the plan and preview callers at the paths shown: the reviewed-apply and merge-approval checks look for runs of those caller files.

| Platform workflow | Caller file in the client | Caller triggers |
| --- | --- | --- |
| `opentofu-plan.yml` | `.github/workflows/opentofu-plan.yml` (required path) | `push` to `main`, `workflow_dispatch` |
| `opentofu-preview.yml` | `.github/workflows/opentofu-preview.yml` (required path) | `pull_request_target` to `main` (`opened`, `reopened`, `synchronize`, `edited`), `push` to `main` |
| `opentofu-apply.yml` | any | `workflow_dispatch` |
| `opentofu-adoption.yml` | any | `workflow_dispatch` |
| `opentofu-drift.yml` | any (optional) | `schedule` on `main` |

Scheduled drift reports are off by default. To opt in, copy the plan caller below to a separate
workflow. Replace its entire `on` block with the schedule below, call `opentofu-drift.yml` at an
exact platform revision containing this workflow, and remove `with`, `actions: read` and
`pull-requests: read`. Keep `contents: read` and `id-token: write` for checkout and platform resolution.
Use plan-only credentials, including for any caller-supplied 1Password token.

```yaml
on:
  schedule:
    - cron: '17 4 * * *'
```

Each stack reports **Clean**, **Changed** or **Failed** in the Actions summary. Review sanitized
differences and open a PR for any remediation. Failed plans fail the run while other stacks continue.
The workflow never uploads plans, reads approvals or applies changes.

The plan caller:

```yaml
name: OpenTofu plan

on:
  push:
    branches: [main]
  workflow_dispatch:
    inputs:
      stack_id:
        description: Registered stack ID (empty plans all stacks)
        type: string

permissions: {}

jobs:
  plan:
    permissions:
      actions: read
      contents: read
      id-token: write
      pull-requests: read
    uses: rm-industries/opentofu-platform/.github/workflows/opentofu-plan.yml@v0.9.1
    secrets:
      OP_SERVICE_ACCOUNT_TOKEN: ${{ secrets.OP_SERVICE_ACCOUNT_TOKEN }}
    with:
      stack_id: ${{ inputs.stack_id }}
```

The plan, apply and preview workflows call `opentofu-plan-stack.yml`, `opentofu-apply-stack.yml` and `opentofu-preview-pr.yml` themselves. A client never calls those directly.

### Pinning a tag

Call every workflow at the same release tag, such as `@v0.9.1`, and upgrade all four callers together. A full 40-character commit SHA works too. Keep optional module sources on their own exact Git refs (`?ref=v0.7.0` or a full SHA). Review module changes separately from caller changes.

Supported OpenTofu versions are `>=1.13.0, <2.0.0`. Pin one exact version in `.opentofu-version` and every root's `required_version`. Upgrade them together in a separate PR. CI exercises encrypted plans at the lower bound and at the repository pin. The generated sample uses that pin.

Workflow inputs and outputs, configuration schemas, CLI contracts and policy behaviour share one release version. Patch releases fix defects, minor releases add compatible features, and breaking changes require a major release with migration notes. Keep legacy callers and explicit credential profiles supported through adoption. Retire them only in a documented breaking release after migration.

The platform's scripts always come from the commit the workflow was called at. A reusable workflow can't see its own ref, so each one starts with a `platform` job. It reads the `job_workflow_ref` and `job_workflow_sha` claims from the job's OIDC token, and every other job checks out the platform at exactly that repository and commit, into `.opentofu-platform` beside the client checkout. The `platform` job holds only `id-token: write`, runs no client code and never prints the token. This is why every caller grants `id-token: write`.

### Upgrading

A client upgrades by changing the tag in all four callers in one PR, for example `@v0.9.1` to `@v0.10.0`. Read the release notes first: a release can add an input, a variable or a permission the callers must grant, and the PR should make those changes too.

What to check on the upgrade PR:

- **The PR preview still runs the old tag.** `pull_request_target` runs the caller from `main`, so the preview comment comes from the current tag, not the proposed one. It should show no changes for every stack, because the PR changes no stack. A change there is drift that predates the upgrade: resolve it first.
- **The diff touches only the callers**, plus whatever the release notes ask for, and every `uses:` names the same tag.
- **Proposed platform sample** runs separately on `pull_request` when callers change. The generated [pin check](examples/client/tests/platform_ref.py) reads the four generated callers. A fresh runner checks out only the proposed public platform ref and runs its synthetic sample with no token permissions, environment, inherited secrets or saved checkout credentials. Never use this result as approval evidence. Existing clients can copy the pin check and corresponding jobs from [validation](examples/client/.github/workflows/validate.yml) before upgrading.
- **After merging**, require a live zero-change plan for every stack on the new pin. Keep deployment disabled during migration. Preserve roots, state identities, backend keys, encryption and existing profiles. Introduce defaults or new credential bindings in a later policy-only PR, then verify again before enabling deployment.
- **Recovery** starts by stopping applies. Revert the grouped caller PR and any dependent configuration in reverse order, then obtain fresh previews and zero-change plans. Reverting Git cannot undo state writes. After partial deployment, inspect each stack's verification result and review a fresh recovery plan for outstanding changes. Never replay a saved plan.

Dependabot can open the upgrade PR. Add [`.github/dependabot.yml`](examples/client/.github/dependabot.yml) to the client; it bumps the pinned tag in every caller in one PR when the platform publishes a release:

```yaml
# Opens one PR when the platform publishes a new release tag, bumping every caller's
# `uses: rm-industries/opentofu-platform/...@<tag>` together.
version: 2
updates:
  - package-ecosystem: github-actions
    directory: /
    schedule:
      interval: weekly
    groups:
      opentofu-platform:
        patterns:
          - rm-industries/opentofu-platform*
```

### What this CI proves, and what it doesn't

The **Sample client** check runs the workflows in `tests/workflow_harness.py`, not on GitHub Actions. It proves the published interface, the selection, the preview rendering and the policy, with a fake `op`, `gh` and `tofu` and an OIDC token the harness mints. It doesn't prove GitHub's own behaviour across organizations: that nested `./.github/workflows/...` calls resolve to the platform at the called commit, that a job's environment secrets and variables take precedence over what the caller passes, and that real OIDC tokens carry the `job_workflow_ref` and `job_workflow_sha` the `platform` job expects. Both initial adopters must verify those behaviours privately before tagging.

### Inputs

| Workflow | Input | Type | Meaning |
| --- | --- | --- | --- |
| `opentofu-plan.yml` | `stack_id` | string, default empty | A registered stack ID. Empty plans every stack. |
| `opentofu-apply.yml` | `stack_id` | string, required | The stack from the reviewed plan. |
| | `plan_run_id`, `plan_artifact_id` | string | The run and artifact IDs from the reviewed plan's summary. Leave both empty with `verify_credentials_only`. |
| | `verify_credentials_only` | boolean, default `false` | Run a zero-change plan with the Deploy credentials instead of applying. |
| | `allow_delete` | boolean, default `false` | Approve every delete in this exact saved plan. |
| `opentofu-adoption.yml` | `stack_id` | string, required | A registered stack with a reviewed `imports.txt`. |
| | `operation` | string, default `plan` | `plan` verifies the imports' plan. `import` imports and verifies zero changes. |
| `opentofu-preview.yml` | none | | The pull request comes from the event. |

`opentofu-plan.yml` has two outputs: `matrix`, the selected stacks as a JSON matrix, and `count`.

### Secrets and variables

Every workflow declares one optional secret, `OP_SERVICE_ACCOUNT_TOKEN`, the 1Password service-account token. Pass it explicitly as in the example: `secrets: inherit` doesn't cross organizations. The bootstrap stores the token as an environment secret on `tofu-plan` and `tofu-apply`, and a job that uses an environment reads that environment's secret ahead of the one the caller passes, so each job gets its own role's token.

For direct GitHub credentials, set `OPENTOFU_CREDENTIAL_SOURCE=github-environment` and create an environment secret named `OPENTOFU_CREDENTIALS` separately in each plan and apply environment. Use a JSON object of string values keyed by the same names as the 1Password Environment. Include the backend access key ID and secret access key, `TOFU_STATE_PASSPHRASE`, and the profile’s provider inputs (the source names for custom mappings). For example, a zone on R2 needs `R2_STATE_ACCESS_KEY_ID`, `R2_STATE_SECRET_ACCESS_KEY`, `TOFU_STATE_PASSPHRASE` and `CLOUDFLARE_API_TOKEN`. Keep this secret scoped to the environment. No caller change or 1Password token is needed. Missing values fail without trying another source. Local plans still use 1Password.

With the built-in profiles, jobs that hold credentials run in the caller's `tofu-plan` and `tofu-apply` GitHub environments and read these variables from them:

| Variable | Meaning |
| --- | --- |
| `OPENTOFU_CREDENTIAL_SOURCE` | `onepassword-service-account` or `github-environment`. |
| `OP_ENVIRONMENT_ID` | The role's 1Password Environment, only for the 1Password source. |
| `R2_STATE_ENDPOINT`, `R2_STATE_REGION` | The R2 state bucket's endpoint, and `auto`. |
| `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_ZONE_ID` | The Cloudflare account and zone. |
| `ORGANIZATION_BILLING_EMAIL` | The organization's billing email, passed only to the `github-organization` stack. |

The bootstrap sets all of them except the billing email. For Backblaze B2, replace the two R2 variables in both GitHub environments with `B2_STATE_ENDPOINT` (the HTTPS S3 endpoint) and `B2_STATE_REGION` (for example `us-west-004`). Supply `B2_STATE_ACCESS_KEY_ID` and `B2_STATE_SECRET_ACCESS_KEY` in each role's 1Password Environment. Keep `TOFU_STATE_PASSPHRASE`, the root's S3 bucket, key and enforced encryption, and the registry's `state_identity` aligned with the existing state. Configure only one backend per environment. Changing endpoints does not migrate state.

### Permissions

Each caller job grants exactly what the called jobs ask for. A job never gets more than its caller grants.

| Workflow | Caller job permissions |
| --- | --- |
| `opentofu-plan.yml` | `actions: read`, `contents: read`, `id-token: write`, `pull-requests: read` |
| `opentofu-preview.yml` | `actions: read`, `contents: read`, `id-token: write`, `pull-requests: write` |
| `opentofu-apply.yml` | `actions: read`, `contents: read`, `id-token: write`, `pull-requests: read` |
| `opentofu-adoption.yml` | `contents: read`, `id-token: write` |

### What the client repository holds

- `opentofu-stacks.json`, the stack registry
- `opentofu-client.json`, the client configuration (below)
- `.opentofu-version`, the OpenTofu version its stacks pin
- `stacks/`, each stack with its `.terraform.lock.hcl`

Every job runs only from `main`. The preview plans each eligible same-repository PR's test merge with the plan credentials, and reads the registry and client configuration from `main`.

Fork PRs are never previewed or planned, because client repositories are public and a plan reads credentials. When a fork PR is opened, the preview workflow comments to say so, and reopening the PR updates that same comment rather than adding another. That job has no environment and no secrets, holds only `pull-requests: write`, and checks out nothing, so no PR code runs. A maintainer can push the change to a branch in the repository to get a preview.

### Reading a generic preview

For unfamiliar resource types, the PR comment shows changed attributes by path, including list positions such as `nodes[0].size`. An absent attribute differs from an explicit `null` and from a value known only after apply. A sensitivity mark on either side hides both values. For `env_vars` maps, the preview shows only variable names and whether each was added, changed or removed, even without sensitivity marks. Mark other secrets sensitive in the configuration because reviewers can see unmarked values. Changed root outputs show their action and name only.

For unfamiliar resources, the renderer also hides exact copies of sensitive scalar values within the same resource change. This covers an unmarked `terraform_data.output` that echoes a sensitive `input` during updates and deletes. Mark transformed values and copies in other resources sensitive separately.

### Land the policy change first

A PR preview runs the workflows, platform tag and client configuration from `main`, never the PR's. A PR that changes both of these groups would be judged by the policy it replaces, so its preview fails with "land the policy change first" and a comment naming both groups of changed paths:

- **Behaviour inputs:** the OpenTofu caller workflows (any file under `.github/workflows/` whose `main` or PR version calls `rm-industries/opentofu-platform/.github/workflows/`, so including the pinned platform tag) and `opentofu-client.json`. Other workflows, such as a site build, don't count. This includes credential mappings, backend settings and approval rules in the client configuration.
- **Stack configuration:** `opentofu-stacks.json`, anything under `modules/`, or under the root of any stack that `main` registers or the PR's registry names, including a stack the PR adds, removes, or adds with an entry the preview rejects.

Merge the behaviour change in its own PR, then update the configuration PR. A PR that changes only one group is previewed as usual. A new stack and provider can land together using the approved defaults, even when the provider is unfamiliar. When GitHub can't list every changed file, or a changed workflow can't be read, the preview fails rather than guess.

The preview caller listens for `edited` so that a PR whose base changes is previewed again, for example when GitHub retargets a stacked PR to `main` after its base branch merges. An edit that changes only the title or body starts no plan: the delete and repository-risk opt-ins are reviews and comments, so no gate reads the PR's text. Merge approval holds until a matching preview exists.

### Planning locally

`scripts/local-plan.sh` plans one stack of a client checkout on your machine with the plan credentials, and prints only the sanitized result CI would show. Use it in place of reading 1Password env files: nothing is ever sourced as shell.

```sh
OPENTOFU_CLIENT_ROOT=/path/to/client /path/to/opentofu-platform/scripts/local-plan.sh <stack-id> <plan-environment-id>
```

- The plan 1Password Environment's ID comes from the second argument or `OP_ENVIRONMENT_ID`.
- The plan's non-secret variables (`R2_STATE_ENDPOINT` or `B2_STATE_ENDPOINT` and `B2_STATE_REGION`, `TF_VAR_cloudflare_account_id`, `TF_VAR_cloudflare_zone_id` and `ORGANIZATION_BILLING_EMAIL`) come from your shell when exported. Missing variables required by the stack are read with `gh` from its profile’s `plan_environment` (`tofu-plan` for built-ins) (its backend variables, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_ZONE_ID` and `ORGANIZATION_BILLING_EMAIL` variables). The repository is `OPENTOFU_CLIENT_REPOSITORY` (`owner/name`) or the one `gh repo view` finds in the checkout. If `gh` can't read them, the command stops and says which to export. `R2_STATE_REGION` defaults to `auto`.
- For custom profiles, store the mapped source credentials and state secrets in the selected plan 1Password Environment. Local planning uses the same mapping as CI and ignores inherited source credentials. GitHub environment secrets cannot be downloaded with `gh`.
- Credentials load as in CI: `op run --environment` starts the platform's credential loader, which runs the private plan and the sanitized rendering. The saved plan, its JSON and the OpenTofu log stay in a private temporary directory that is removed on exit. A failed step names the step, never its output.
- The Environment's values can't change what runs: the stack, its root and credential profile travel as arguments, and the inner stages run in a bash that ignores `BASH_ENV` and `SHELLOPTS`, with tracing off. The inner stages refuse to run unless the command itself started them.
- If 1Password doesn't load the Environment within `LOCAL_PLAN_OP_TIMEOUT` seconds (default 45), the command stops with "1Password is locked or not signed in". Unlock the app or run `op signin`, check the Environment ID, and try again. A stopped `op` and everything under it gets SIGTERM, then SIGKILL after `LOCAL_PLAN_KILL_GRACE` seconds (default 5). Interrupting the command does the same and exits 130 (Ctrl-C) or 143 (SIGTERM).
- Use a platform checkout at the tag the client pins, so the local policy matches CI's.

## Sample client

[`examples/client`](examples/client) is the [generator](#generating-a-client-repository)'s output for [`examples/client-manifest.json`](examples/client-manifest.json) with the website stack, at the tag in `Harness.DEFAULT_TAG`. `tests/test_client_repository.py` fails if the two differ. The **Sample client** check validates its stacks and runs it through the reusable workflows with `tests/workflow_harness.py`. The harness checks each call against the workflow's declared inputs, secrets and permissions, then runs the jobs with a fake `op`, `gh` and `tofu`, so stack selection, the PR preview comment and the policy classification run end to end without credentials.

## Generating a client repository

`scripts/client_repository.py` writes a new client infrastructure repository from a [client manifest](#client-manifest):

```sh
python3 scripts/client_repository.py --manifest client.json --tag vX.Y.Z --output ../infrastructure [--website]
```

It writes the stack registry, `opentofu-client.json`, `.opentofu-version`, a README with only that client's stacks and decisions, AGENTS.md, `.gitignore`, `.editorconfig`, the Dependabot configuration, the four callers pinned at `--tag`, a credential-free `validate.yml` (formatting, `tofu validate` against the lock files, the **Stack guards** check in `tests/test_stack_guards.py`, and gitleaks on each PR), and these stacks, each with its lock file:

- the zone: DNSSEC and TLS settings, plus null MX, SPF `-all` and DMARC `p=reject` when `email_on_domain` is `false`
- the GitHub repositories stack, which adopts the infrastructure repository itself with `imports.txt`
- the organization settings, with Dependabot and the dependency graph on for new repositories. They are adopted, never created: `github_organization_settings` is a singleton, so the policy blocks a create, which would overwrite every live setting. Before the stack's first plan, its `imports.txt` binds it to the organization's numeric ID and `organization.tf` declares the live settings, and `opentofu-adoption.yml` imports it. The setting that makes outside contributors' workflows need approval isn't among them: the pinned GitHub provider can't manage it, so onboarding applies it, and the generated README says so.
- with `--website`, the website hosting stack. It creates no Cloudflare token: RM's control plane creates the website deploy token, and the stack sets the `production` environment's `CLOUDFLARE_API_TOKEN` secret from that token sealed with the environment's public key (`value_encrypted` and `key_id`). The two locals in its `github.tf`, `cloudflare_api_token_ciphertext` and `cloudflare_api_token_key_id`, start as placeholders the plan refuses; fill them from `gh secret set CLOUDFLARE_API_TOKEN --no-store --env production --repo <organization>/<organization>.github.io` and `gh api repos/<organization>/<organization>.github.io/environments/production/secrets/public-key --jq .key_id`. Stack guards refuses a plain `value` or `plaintext_value` (other than the public account ID), `ignore_changes` on a secret, and any `cloudflare_account_token` in the client repository. With the manifest's `website_staging`, the stack also gets `staging.tf`: the [non-production website](#non-production-website) behind Cloudflare Access, deployed only from `branch`, with its own sealed deploy token secret and the service token's credentials as `CF_ACCESS_CLIENT_ID` and `CF_ACCESS_CLIENT_SECRET`. Stack guards allows a secret's `value` to be only the account ID or a service token's `client_id` or `client_secret`.

The output directory must not exist or be empty. The files come from the templates in `scripts/client_template/`. To change what every client gets, edit a template and regenerate the sample client:

```sh
rm -r examples/client
python3 scripts/client_repository.py --manifest examples/client-manifest.json --tag <Harness.DEFAULT_TAG> --website --output examples/client
```

## Client configuration

A client repository describes itself in `opentofu-client.json`, beside its stack registry `opentofu-stacks.json`. Set `OPENTOFU_CLIENT_CONFIG` to read it from another path.

```json
{
  "zone": "example.com",
  "website": {
    "repository": "example-org.github.io",
    "pages_project": "example-site",
    "staging": {
      "pages_project": "example-site-dev",
      "environment": "staging",
      "host": "dev"
    }
  }
}
```

| Field | Used by | Meaning |
| --- | --- | --- |
| `zone` | `cloudflare-zone`, `website-hosting` | The Cloudflare zone. The zone profile owns its apex SPF and null MX records and `_dmarc`. The hosting profile owns the apex and `www` website records. |
| `website.repository` | `website-hosting` | The GitHub repository whose `production` environment receives the sealed Pages deploy token. |
| `website.pages_project` | `website-hosting` | The Cloudflare Pages project and its custom domains. |
| `website.staging` | `website-hosting` | Optional: a non-production website behind zone-level Cloudflare Access (below). `pages_project` is a second Pages project, other than `website.pages_project`. `environment` is the repository's GitHub environment for it, other than `production`. `host` is one DNS label other than `www`, such as `dev`: the site is `<host>.<zone>`. All three are required. |

Every field is optional. When a field is missing, or the file is, no profile owns the resources that field names, so their plans are blocked. A field of the wrong type is an error. GitHub repository ownership comes from the [client manifest](#client-manifest), which stays in the operator's private repository. Supplemental credential mappings use the client configuration below.

### Enabling reviewed deployment

Deployment defaults to `plan-only`, including for existing callers. To enable deployment,
land a separate policy PR adding this field to `opentofu-client.json`.

```json
{
  "deployment": {
    "default": "automatic",
    "stacks": {"example-zone": "manual", "example-website": "plan-only"}
  }
}
```

`manual` permits reviewed dispatch only. `automatic` also permits apply on a main push.
`push-only` permits only reviewed post-merge apply on a main push. It leaves manual
planning available and blocks manual apply even with delete confirmation. To restrict
one stack, set `"stacks": {"example-zone": "push-only"}` under an `automatic` default.
Stack overrides must name registered stacks and may only restrict the default. Existing profile safeguards still apply.
Both routes require a successful preview before an eligible approval or authorized
self-merge. High-impact changes also require the preview-specific opt-in. Dispatch
checks the current main commit against the merged PR and requires a fresh saved plan.
If resources, outputs, state identity or OpenTofu version differ, obtain a fresh PR
preview and review. Informational drift appears in the summary without blocking apply.

On a main push, every registered stack must match its reviewed preview before any
automatic apply starts. A clean plan skips apply only if its preview was also clean.
If a reviewed change disappears, the gate holds all stacks. Independent states can then
deploy concurrently. Jobs for the same state queue until read-only verification finishes.

If deployment partially succeeds, check each stack’s apply result and fresh plan in
the run summary. Leave verified stacks alone. If verification could not run, dispatch
a fresh plan for that stack. Review remaining changes in a new PR before deploying
again. The workflow never retries an apply or rolls back another stack automatically.

### Registering stacks with defaults

In a separate policy PR, add `"stack_defaults": {"credential_profile": "cloudflare-zone"}` to
`opentofu-client.json`, choosing an existing profile. Then add a member like this to
`opentofu-stacks.json` alongside the new root's infrastructure in one PR.

```json
{
  "example-dns": {"root": "stacks/example-dns", "state_identity": "example-dns"}
}
```

Preview uses the base branch's default. Each root and state identity must be unique. Preview rejects
removing or rebinding existing stacks and choosing a different profile for a new stack. Existing explicit
profiles keep their environments. Changing the default affects every implicit registration after merge.
To preserve bindings, first pin those entries to their current profile in a separate PR. Without
`stack_defaults`, the existing explicit-profile registry rules continue to apply.

### Provider credentials

Add profiles to the trusted `opentofu-client.json` in a policy PR. For example, these fields
let a new stack inherit a read-only token for preview and a different token for deployment.

```json
{
  "stack_defaults": {"credential_profile": "example"},
  "credential_profiles": {
    "example": {
      "plan_environment": "example-plan",
      "apply_environment": "example-deploy",
      "variables": {"EXAMPLE_TOKEN": "SERVICE_TOKEN"}
    }
  }
}
```

Configure each GitHub environment with its own scoped 1Password Environment. Store the
read-only and deployment values under the same source name (`SERVICE_TOKEN`) in their
respective stores. Keep deployment secrets out of every plan store. Profiles may share
environments within a role. Plan and apply environment names must be disjoint across all
profiles. Built-in names are reserved. A proposed new stack can use a custom profile only
through the trusted default.

To restrict a custom profile, add a nonempty `allowed_stacks` object alongside
`variables` in that profile. Each key is a stack ID and each value must contain
exactly the canonical root and state identity.

```json
{
  "allowed_stacks": {
    "example-dns": {"root": "stacks/example-dns", "state_identity": "example-dns"}
  }
}
```

Land the policy first. The listed stacks need not exist yet. Explicit and inherited
profile selections must match all three fields during registry validation and again
before CI or local plans load provider credentials. Omit `allowed_stacks` to keep
the profile unrestricted by stack.

For an existing root that reads `var.state_passphrase`, add
`"state_passphrase_alias": "TF_VAR_state_passphrase"` alongside `variables` in its
custom credential profile. Local plans and both CI roles then supply the same
`TOFU_STATE_PASSPHRASE` under that name and the default `TF_VAR_shared_state_passphrase`.
Keep the existing secret and encryption configuration. No state migration is needed.
This is the only supported alias. Both destinations and the state secret are
reserved and cannot be used in provider mappings.

To add credentials to an existing repository stack, land a separate policy PR
changing only `opentofu-client.json`. For example, if `example-repositories` is
already registered with the built-in `github-repositories` profile, use

```json
{
  "github_repository_stack": "example-repositories",
  "github_repository_variables": {
    "TF_VAR_first_service_token": "FIRST_SERVICE_TOKEN",
    "TF_VAR_second_service_token": "SECOND_SERVICE_TOKEN",
    "GITLAB_TOKEN": "MIRROR_TOKEN"
  }
}
```

Omit `github_repository_stack` to retain the default ID `github-repositories`.
An explicit ID requires a nonempty mapping and replaces the default selection.
The organization stack cannot be selected. Other stacks sharing the profile or
store receive none of these mappings.

Use Terraform destinations distinct from the platform's App, billing, Cloudflare
and state inputs. The only native destination is the GitLab provider's optional
`GITLAB_TOKEN`. Use source names allowed for custom profiles, excluding the
built-in Cloudflare token. Supply every configured source alongside the App
credentials in the local plan Environment and both CI stores, with separate
read and write values. Declare Terraform inputs sensitive.

Before tagging, rerun all eight consumer compatibility checks on the exact
merged candidate SHA. Verify the existing stack ID, normalized App credentials,
both Terraform inputs and native token together in local planning and CI read
and write paths. Confirm sibling isolation and failure before execution when
a source is missing. Record results privately and repeat if the SHA changes.

Optional policy presets in `opentofu-client.json` add restrictions to any number of
profiles. Land policy edits separately from stack changes. For example, add these keys
alongside `credential_profiles` to restrict tokens and elevate visibility changes.

```json
{
  "policy_presets": {
    "restricted": {
      "scope": {"example_token": {"account_id": ["example"]}},
      "permissions": {"example_token": {"permissions": ["read", "list"]}},
      "elevated": {"example_repository": ["visibility"]}
    }
  },
  "profile_policies": {"example": "restricted"}
}
```

Rules match exact resource types and top-level attributes. On every existing and planned
side, each scope value must be listed and each permissions array must be a subset of
the listed strings. A `null` scope entry requires the attribute to be absent or null.
Missing or invalid ownership values and unknown restricted fields
block apply even with approval. Changes to elevated fields require the matching
`/opentofu-allow-repository-risk` confirmation on a reviewed merge. Unlisted types keep
their usual policy. Presets cannot reuse profile names, remove built-in restrictions or
downgrade deletes and replacements.

Three optional preset keys accept nonempty lists of exact strings. For example,
`"allowed_types": ["example_identity_provider"]` restricts the stack to one type.
`"allowed_addresses": ["example_identity_provider.main"]` restricts it to one
full resource address. Both lists apply when present, including to unchanged
resources in the plan. Independently, `"prevent_destroy": ["example_bucket.state"]`
blocks deletion and replacement of that address even with confirmation, and
`"prevent_create": ["example_bucket.state"]` blocks its creation and replacement.
Use full module paths and instance keys where applicable. There is no wildcard matching.

For tokens with nested grants, add `token_roles` to the preset. Each resource type
maps exact token names to allowed grants. For example,

```json
{
  "token_roles": {
    "example_token": {
      "example-reader": [{
        "resources": {"zone.example": "*"},
        "permission_groups": [{"id": "read", "meta": {"scope": "zone"}}]
      }]
    }
  }
}
```

Every existing and planned token must have a listed name and nonempty `policies`.
Each statement must have effect `allow`, the exact resource map of one grant
(object or JSON-encoded object, including any nested keys and literal wildcards),
and a nonempty subset of that grant's permission group objects. Group IDs and
any scope metadata must match exactly. Unknown names or policies block apply.
Keep account restrictions in `scope` alongside these rules.

Each mapping key is a destination and its value names a required source. Use uppercase
credential names ending in `_TOKEN`, `_KEY`, `_SECRET`, `_PASSWORD`, `_ID`, `_PEM` or
`_PASSPHRASE`, outside reserved control and state namespaces. Destinations can also be
`TF_VAR_<identifier>` except the state passphrase. Credential mappings supply inputs only.
For required non-secret inputs, add e.g. `"inputs": ["TF_VAR_cloudflare_zone_id"]`
alongside `variables`. Only `TF_VAR_cloudflare_zone_id` and `TF_VAR_cloudflare_account_id`
are supported. Set `CLOUDFLARE_ZONE_ID` or `CLOUDFLARE_ACCOUNT_ID` in each role’s GitHub
environment. Local plans use exported `TF_VAR_` values first, then the plan environment.
Missing or empty inputs and conflicts with credential destinations fail before OpenTofu runs.
Land binding changes separately from stack changes under the policy-first rule.

Custom profiles use generic change summaries and require explicit opt-in for deletes and replacements.

### Non-production website

With `website.staging`, the `website-hosting` profile also owns:

- the second Pages project, and its Pages domain on `<host>.<zone>` only
- a proxied CNAME for `<host>.<zone>`, pointing at that project
- the named GitHub environment in `website.repository`, its deployment branch policy and its environment secrets. Two of them may hold the service token's credentials before the token exists: `CF_ACCESS_CLIENT_ID`, waiting only for a new token's `client_id`, and `CF_ACCESS_CLIENT_SECRET`, waiting only for its `client_secret`. So the website's CI can reach the site through Access, and nobody handles the credentials.
- the Access gate, covering only `<host>.<zone>`:
  - a self-hosted `cloudflare_zero_trust_access_application` on the configured zone (`zone_id` is `var.cloudflare_zone_id`)
  - `cloudflare_zero_trust_access_policy`: an `allow` policy that includes only emails, or a `non_identity` (service auth) policy that includes only service tokens. Cloudflare keeps reusable policies on the account, so the policy's `account_id` is `var.cloudflare_account_id`. A policy is owned only when the gate is the one application using it, and the gate may use only the stack's own policies, each by reference.
  - a `cloudflare_zero_trust_access_service_token` on the configured zone

Creating and updating these, in one PR, is routine. Deleting or replacing any of them, the Access application and policies included, needs the delete opt-in. The policy's email list comes from a sensitive variable, and the preview shows it only as `_sensitive_`. The service token's secret is never shown. The application's domain, each policy's decision and the token's name stay visible. Access on another zone or host, a third Pages project, another environment, a record for another host, a policy letting everyone or any service token in, and a policy attached to another application are all blocked.

The generator writes this as `staging.tf` from the manifest's `website_staging`. Before its first apply:

- **Token permissions.** The client's Plan token needs read and the Deploy token needs edit on the zone's **Access: Apps and Policies** and **Access: Service Tokens**, and on the account's **Access: Apps and Policies**, which covers the reusable policies.
- **The email list.** Set `TF_VAR_access_emails`, a JSON list such as `["reviewer@example.com"]`, in both 1Password Environments. The plan fails without it.
- **The deploy token.** Seal the website deploy token for the new environment into the `staging_cloudflare_api_token_*` locals, as for `production`.

Access gates only `<host>.<zone>`. The project's own `pages.dev` address isn't on the zone, so the gate doesn't cover it.

## Client manifest

One JSON manifest per client decides every name that client uses. It lives in the operator's private infrastructure repository, not here. The platform ships its schema, validator, defaults and naming check in `scripts/client_manifest.py`, the only place the defaults are defined. The bootstrap wizard and the onboarding skills read names through it. The fixture is [`tests/fixtures/client-manifest.json`](tests/fixtures/client-manifest.json).

```sh
python3 scripts/client_manifest.py validate client.json        # every schema error; exit 1 if any
python3 scripts/client_manifest.py check-names client.json     # every naming-convention violation; exit 1 if any
python3 scripts/client_manifest.py resolve client.json         # the manifest with every default filled in
python3 scripts/client_manifest.py get client.json onepassword.vault
python3 scripts/client_manifest.py zone-id client.json         # the zone ID; exit 1 until the domain is bought
python3 scripts/client_manifest.py authorization client.json [--require]
```

A minimal manifest holds only the required fields. Every other name is derived from them:

```json
{
  "code": "EX",
  "display_name": "Example Client",
  "organization": "example-org",
  "domain": "example.com",
  "email_on_domain": false,
  "authorization": "missing"
}
```

| Field | Required | Default | Rule |
| --- | --- | --- | --- |
| `code` | yes | | 2 to 8 upper-case letters and digits, starting with a letter. Used in machine-facing names. |
| `display_name` | yes | | Non-empty. Used in human-facing names. |
| `organization` | yes | | The GitHub organization. |
| `domain` | yes | | Lower case, such as `example.com`. |
| `zone_id` | no | none until the domain is bought | 32 hex characters, or `null`: a resolved manifest holds `null` until then and still loads. Anything scoped to the zone stops with an error while it's missing. |
| `email_on_domain` | yes | | `true` or `false`. |
| `onepassword.vault` | no | the display name | |
| `onepassword.environments.plan`, `.deploy` | no | `<CODE> CI - Plan`, `<CODE> CI - Deploy` | `<CODE> CI - <Role>`. The two must differ. |
| `onepassword.service_accounts.plan`, `.deploy` | no | `<CODE> OpenTofu Plan`, `<CODE> OpenTofu Deploy` | |
| `onepassword.items.r2-state` | no | `Cloudflare - <CODE> - OpenTofu State` | Machine credential, `API_CREDENTIAL`. |
| `onepassword.items.cloudflare-read`, `cloudflare-write` | no | `Cloudflare - <CODE> - OpenTofu Plan`, `… Deploy` | Machine credentials, `API_CREDENTIAL`. |
| `onepassword.items.passphrase` | no | `OpenTofu - <CODE> - State Encryption` | Passphrase, `PASSWORD`. |
| `onepassword.items.plan-service-account`, `deploy-service-account` | no | `Service Account Auth Token: <service account>` | 1Password's own title, `API_CREDENTIAL`. |
| `onepassword.items.plan-app`, `deploy-app` | no | `GitHub App - <App name>` | GitHub App, `SECURE_NOTE`. |
| `onepassword.item_categories.<item>` | no | the item's category above | A 1Password item category. The naming check accepts only the item's own category. |
| `github_apps.plan`, `.deploy` | no | `<CODE> OpenTofu Plan`, `<CODE> OpenTofu Deploy` | At most 34 characters, GitHub's limit. |
| `state_bucket` | no | `<organization>-opentofu-state` | An R2 bucket name. |
| `pages_project` | no | `<organization>` | A Cloudflare Pages project name. |
| `website_staging` | no | none | `null`, or `{host, pages_project, environment, branch}` for a [non-production website](#non-production-website). `host` is required: one DNS label other than `www`. `pages_project` defaults to `<pages_project>-<host>` and must differ from `pages_project`. `environment` defaults to the host and can't be `production`. `branch`, the only branch that deploys it, defaults to the host and can't be `main`. The generator needs `--website` with it. |
| `infrastructure_repository` | no | `infrastructure` | A GitHub repository name in the organization. |
| `cloudflare_tokens.state`, `.read`, `.write` | no | `<CODE> OpenTofu state`, `<CODE> OpenTofu read`, `<CODE> OpenTofu write` | The names of the state, read and write tokens the operator's control plane creates. |
| `cloudflare_tokens.website` | no | `<organization> website Pages deploy` | The name of the website deploy token RM's control plane creates. |
| `authorization` | yes | | `"missing"`, or `{approver, date, scope, agreement_link}`: `date` is `YYYY-MM-DD` and `agreement_link` is an `https://` link. |
| `quicken_customer` | no | none | Non-empty, or `null`. |

Any name can be overridden. Titles that embed another name follow its override: overriding `github_apps.plan` also changes the default `plan-app` item title. The validator reports every error at once, rejects unknown fields, rejects control characters (`\x00`–`\x1f`, `\x7f`) in every text field, and rejects two items with the same title.

**The naming check** enforces the vault convention, and reports every violation:

- Every name and title uses the ASCII hyphen-minus (`-`), which every keyboard has, and is split on ` - ` only.
- Environment names are `<CODE> CI - <Role>`.
- Machine-credential, human, recovery and passphrase titles are `<Subject> - <CODE> - <Purpose>`.
- A service-account token keeps 1Password's own title, `Service Account Auth Token: <service account>`.
- A GitHub App's credentials are titled `GitHub App - <App name>`.
- No part of a name or title may hold a dash or look-alike: a hyphen, en or em dash, minus sign (U+2212), non-breaking hyphen, small or fullwidth hyphen-minus, or any other Unicode dash.
- Each item has its category: Cloudflare credentials and service-account tokens are `API_CREDENTIAL`, the passphrase is `PASSWORD`, and GitHub App items are `SECURE_NOTE`. Each item is created with the category the manifest resolves.

**The authorization** may be `"missing"`, so technical work can start before the agreement is signed. `authorization` prints `recorded` or `missing`. A missing agreement is a warning by default. With `--require`, it is refused (exit 1). Onboarding phases warn, and handover requires it.

## Bootstrap

`scripts/bootstrap/wizard.sh` walks an operator through a client's bootstrap in three stages. It reads every name from the client manifest and refuses a manifest that fails the schema or the naming check:

| Stage | What it does |
| --- | --- |
| 1. GitHub Apps | Creates the Plan and Deploy Apps from their manifests, installs them on all repositories and files each App's credentials in the vault. |
| 2. 1Password Environments check | Creates nothing. Finds the two Environments, checks the vault holds every item, and proves each service account loads its own Environment and nothing else. |
| 3. GitHub environments | Sets the `tofu-plan` and `tofu-apply` environments' variables and service-account token on the infrastructure repository. |

The wizard creates no Cloudflare credential. The operator's control plane creates the state bucket, its token and the read and write tokens, named by `cloudflare_tokens`, and the operator's op script files them in the vault with the field labels below. The wizard doesn't create the vault, the Environments or the service accounts, and doesn't fill the Environments. Before stage 2, the operator's own signed-in `op` steps create, in this order, the vault, the two Environments with their values, and the two service accounts, each with read access to the vault (a service account's access is fixed when it's created). Granting each service account its Environment is done in the 1Password web app. OpenTofu itself writes nothing to 1Password.

Stage 2 reads each item by its manifest title and these field labels (`ITEM_FIELDS` in `scripts/bootstrap/helper.py`); whatever files the items must use them:

| Item | Fields |
| --- | --- |
| `r2-state` | `access key`, `secret access key` |
| `cloudflare-read`, `cloudflare-write`, `plan-service-account`, `deploy-service-account` | `credential` |
| `passphrase` | `password` |
| `plan-app`, `deploy-app` | `app_id`, `installation_id`, `private_key` (stage 1 files them) |

```sh
scripts/bootstrap/wizard.sh --manifest client.json                      # run every stage not yet done
scripts/bootstrap/wizard.sh --manifest client.json --from 2             # rerun stage 2 and every stage after it
scripts/bootstrap/wizard.sh --manifest client.json --stage 1            # run stage 1 alone, done or not
scripts/bootstrap/wizard.sh --manifest client.json --dry-run            # print every stage's steps; run nothing
scripts/bootstrap/wizard.sh --manifest client.json --dry-run --stage 2  # print one stage's steps
scripts/bootstrap/wizard.sh --status                                    # show which stages are done
```

`BOOTSTRAP_MANIFEST` can stand in for `--manifest`. `--stage` and `--from` can't be combined. A dry run prints each step with the manifest's names, shows values the wizard finds while running as `<NAME>`, and calls neither `op` nor `gh`. The expected dry-run output for the fixture manifest is in `tests/fixtures/bootstrap-dry-run/`.

The wizard also reads two identifiers that aren't names:

| Variable | Default |
| --- | --- |
| `BOOTSTRAP_VAULT_ID`, the ID of the manifest's vault | none: required |
| `BOOTSTRAP_CLOUDFLARE_ACCOUNT_ID`, the account that holds the zone and state bucket | none: stage 3 needs it |

The Apps are created before the infrastructure repository exists, so their manifests send GitHub back to the organization page (`https://github.com/<organization>`, with `?code=…&state=…`), and their inactive webhook points there too. Copy that whole address-bar URL into the wizard.

The App manifests it posts to GitHub grant Issues: read to the Plan App and write to the Deploy App.

## Development

```sh
python3 -m unittest discover -s tests   # Python 3.9 or newer, bash 5
bash scripts/check-opentofu.sh          # tofu fmt, and validate and test each module
bash tests/check-private-tofu-plan.sh   # OpenTofu from .opentofu-version, and jq
```

This repository is public. Client repositories consume it, and nothing flows back, so fixtures use only `example.com`, `example-org` and `example-site`. CI fails on a real email address, and gitleaks scans every pull request. When code comes over from a client repository, run `tests/test_no_client_data.py` locally with `CLIENT_DATA_DENYLIST` set to that client's names and IDs.

Pull requests must pass the **Formatting and OpenTofu**, **Unit tests**, **Minimum OpenTofu**, **Sample client** and **Secret scanning** checks. The same checks run on every push to `main` and on every `v*` tag, so each release tag a client pins was validated as tagged.

A release PR bumps the tag in the example callers, the README's caller snippet and `Harness.DEFAULT_TAG` to the tag it will get, and the tag goes on that PR's merge commit. The **Sample client** check fails if they disagree.

### Release checklist

1. Require green PR validation, then record the exact merged candidate SHA and its passing `main` validation run. Check generated sample parity, legacy profiles, the unfamiliar provider with an R2 policy preset and isolated B2 plan and deploy environments. Confirm the encrypted update, delete and zero-change checks at 1.13.0 and the current pin.
2. Before tagging, both initial adopters must separately test that SHA with their existing configuration and proposed migration. Keep the authoritative preview on the trusted base. In each private validation environment verify caller resolution, credential isolation, live zero-change plans and revert. Record the SHA, run links and outcomes privately. Missing evidence blocks release. A changed SHA requires fresh evidence.
3. Tag only the validated commit. Verify the tag resolves to that SHA and repeat validation on the tag, including both private checks, before recommending adoption. If a check fails, stop rollout, keep consumers on their previous pins and validate a new candidate. Never move a published tag.
