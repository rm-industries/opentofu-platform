# {{display_name}} infrastructure

OpenTofu stacks for {{display_name}}: the `{{domain}}` zone and the `{{organization}}` GitHub organization{{website_summary}}.

Everything general lives in the [OpenTofu platform](https://github.com/rm-industries/opentofu-platform#readme): how the workflows plan, preview and apply, the policy and its opt-ins, the credential profiles, local plans and upgrading. This README covers only this repository's stacks and decisions.

## Stacks

| Stack ID | Root | Credential profile | Manages |
| --- | --- | --- | --- |
{{stack_rows}}

## Decisions

- **Public repository.** Resource IDs, such as the zone, account and App installation IDs, are public by design. Secrets and state never are: credentials load from 1Password at run time, and state is encrypted in the `{{state_bucket}}` bucket.
- **Pull requests from forks** are never previewed or planned. The preview workflow comments on them to say so.
- **Email:** {{email_decision}}
{{website_decisions}}
## Upgrading the platform

The four callers in `.github/workflows` pin one platform release tag. Dependabot opens a PR that bumps it in all four; follow the platform README's upgrade checklist before merging.
