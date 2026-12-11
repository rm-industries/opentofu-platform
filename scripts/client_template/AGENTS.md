# Agent notes

This repository is public. Resource IDs are public by design; never commit a secret, a state file, a saved plan or a 1Password value.

- Stacks: `opentofu-stacks.json` registers each stack's root, state identity and credential profile. The stacks are under `stacks/`, each with its `.terraform.lock.hcl`.
- Client configuration: `opentofu-client.json`, read by the platform's ownership rules.
- Credential profiles, ownership rules and the plan policy live in the platform, not here: see its [README](https://github.com/rm-industries/opentofu-platform#readme) and AGENTS.md.
- Workflows: `.github/workflows/opentofu-*.yml` call the platform's reusable workflows at one pinned tag. Change the tag in all four together; Dependabot opens that PR.
- Land the policy change first: a PR that changes a caller workflow or `opentofu-client.json` must not also change a stack.
- Local plans: run the platform's `scripts/local-plan.sh` from a platform checkout at the pinned tag. Never read or source 1Password env files.
