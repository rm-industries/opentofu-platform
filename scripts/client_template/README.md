# {{display_name}} infrastructure

OpenTofu stacks for {{display_name}}: the `{{domain}}` zone and the `{{organization}}` GitHub organization{{website_summary}}.

Everything general lives in the [OpenTofu platform](https://github.com/rm-industries/opentofu-platform#readme): how the workflows plan, preview and apply, the policy and its opt-ins, the credential profiles, local plans and upgrading. This README covers only this repository's stacks and decisions.

## Stacks

| Stack ID | Root | Credential profile | Manages |
| --- | --- | --- | --- |
{{stack_rows}}

## Decisions

- **Public repository.** Resource IDs, such as the zone, account and App installation IDs, are public by design. Secrets and state never are: credentials load from 1Password at run time, and state is encrypted in the `{{state_bucket}}` bucket.
- **Organization settings are adopted, never created.** `github_organization_settings` is a singleton, so creating it would overwrite every live setting of `{{organization}}`, and the platform's policy blocks that create. Before the organization stack's first plan, `stacks/github/organization/imports.txt` binds it to the organization's numeric ID and `organization.tf` declares each setting as GitHub reports it; then `opentofu-adoption.yml` imports it, ending with no changes. The onboarding registers the stack only with that adoption.
- **Pull requests from forks** are never previewed or planned. The preview workflow comments on them to say so.
- **Workflows from outside contributors need approval.** The `integrations/github` provider this repository pins ({{github_provider_version}}) can't manage that organization setting yet ([integrations/terraform-provider-github#2108](https://github.com/integrations/terraform-provider-github/issues/2108)), so the onboarding's security phase applies and verifies it, and the organization stack leaves it out.
- **Email:** {{email_decision}}
{{website_decisions}}
## Upgrading the platform

The four callers in `.github/workflows` pin one platform release tag. Dependabot opens a PR that bumps it in all four; follow the platform README's upgrade checklist before merging.
