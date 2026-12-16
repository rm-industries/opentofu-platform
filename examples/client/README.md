# Example Org infrastructure

OpenTofu stacks for Example Org: the `example.com` zone and the `example-org` GitHub organization, with the website's hosting.

Everything general lives in the [OpenTofu platform](https://github.com/rm-industries/opentofu-platform#readme): how the workflows plan, preview and apply, the policy and its opt-ins, the credential profiles, local plans and upgrading. This README covers only this repository's stacks and decisions.

## Stacks

| Stack ID | Root | Credential profile | Manages |
| --- | --- | --- | --- |
| `example-zone` | `stacks/cloudflare/zone/example.com` | `cloudflare-zone` | The zone's DNSSEC and TLS settings, and the records that refuse email. |
| `github-repositories` | `stacks/github/repositories` | `github-repositories` | This repository's settings. |
| `github-organization` | `stacks/github/organization` | `github-repositories` | The organization's settings and new-repository defaults. |
| `example-website` | `stacks/website/example.com` | `website-hosting` | The Cloudflare Pages project `example-site`, its `www` and apex records, the apex redirect, and the sealed deploy token secret in `example-org.github.io`'s `production` environment; and the non-production project `example-site-dev` on `dev.example.com`, its `staging` environment and the Cloudflare Access gate in front of it. |

## Decisions

- **Public repository.** Resource IDs, such as the zone, account and App installation IDs, are public by design. Secrets and state never are: credentials load from 1Password at run time, and state is encrypted in the `example-org-opentofu-state` bucket.
- **Organization settings are adopted, never created.** `github_organization_settings` is a singleton, so creating it would overwrite every live setting of `example-org`, and the platform's policy blocks that create. Before the organization stack's first plan, `stacks/github/organization/imports.txt` binds it to the organization's numeric ID and `organization.tf` declares each setting as GitHub reports it; then `opentofu-adoption.yml` imports it, ending with no changes. The onboarding registers the stack only with that adoption.
- **Pull requests from forks** are never previewed or planned. The preview workflow comments on them to say so.
- **Workflows from outside contributors need approval.** The `integrations/github` provider this repository pins (6.13.0) can't manage that organization setting yet ([integrations/terraform-provider-github#2108](https://github.com/integrations/terraform-provider-github/issues/2108)), so the onboarding's security phase applies and verifies it, and the organization stack leaves it out.
- **Email:** `example.com` sends and receives no email. The zone publishes a null MX record, SPF `-all` and DMARC `p=reject`, so nobody can send mail as the domain.
- **Website:** `www.example.com` is canonical and the bare domain redirects to it. The site deploys from `example-org.github.io` to the Cloudflare Pages project `example-site`, with a Pages Write token RM's control plane creates. This repository holds only the token sealed with the `production` environment's public key, and the **Stack guards** check refuses a plain value, `ignore_changes` on the secret, or a Cloudflare token in this repository. Rotate the token by sealing the new one and replacing the ciphertext and its key ID in a reviewed PR.
- **Non-production website:** `dev.example.com` serves the Pages project `example-site-dev`, deployed from the `staging` branch through the `staging` environment, with the same deploy token sealed for that environment. Zone-level Cloudflare Access lets in only the emails in `TF_VAR_access_emails`, a sensitive list in both 1Password Environments, and the stack's service token. The Plan and Deploy tokens need Access permissions for this; see the platform README. Access doesn't cover the project's `pages.dev` address.

## Upgrading the platform

The four callers in `.github/workflows` pin one platform release tag. Dependabot opens a PR that bumps it in all four; follow the platform README's upgrade checklist before merging.
