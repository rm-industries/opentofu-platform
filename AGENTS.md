# Agent notes

This repository is public. Never add a client's names, domains, account, zone, App or installation IDs, or real email addresses. Fixtures use `example.com`, `example-org` and `example-site`. When bringing code over from a client repository, run `tests/test_no_client_data.py` with `CLIENT_DATA_DENYLIST` set to that client's names and IDs.

- Policy: `.github/ci/plan_policy.py` (rollout policy) and `scripts/reviewed_plan.py` (per-change classification and unknown values).
- Profiles: `scripts/stack_profiles.py`, one `StackProfile` per credential profile. Credential environments are in `.github/ci/credential-profiles.json`.
- Client config: `opentofu-client.json` in the client repository, read by `stack_profiles.client_config()`. The shape is in the README. The test fixture is `tests/fixtures/opentofu-client.json`; `tests/fixtures/opentofu-client-staging.json` adds the optional non-production website (`website.staging`), tested in `tests/test_website_staging_plan.py`.
- Client manifest: `scripts/client_manifest.py` holds its schema, validator, naming defaults and naming check, the only place the defaults live. The README's "Client manifest" section lists each field, default and rule. The fixture is `tests/fixtures/client-manifest.json`.
- Bootstrap: `scripts/bootstrap/`, reading every name from the client manifest (`--manifest PATH` or `BOOTSTRAP_MANIFEST`). Never hard-code a name there. Dry-run goldens are in `tests/fixtures/bootstrap-dry-run/`; regenerate them with `BOOTSTRAP_UPDATE_GOLDEN=1` and review the diff.
- Workflows: `.github/workflows/opentofu-*.yml`, reusable. Each starts with a `platform` job that resolves the called commit from the OIDC token, and the other jobs run the CI code from `.opentofu-platform`, a checkout of that commit. The scripts read the client from the working directory, or `OPENTOFU_CLIENT_ROOT`.
- Generator: `scripts/client_repository.py` writes a client repository from a manifest, from the templates in `scripts/client_template/`. `examples/client` is its output for `examples/client-manifest.json`, and `tests/test_client_repository.py` fails if they differ: edit the template, then regenerate the example (README, "Generating a client repository").
- Sample client: `examples/client`, run end to end by `tests/test_sample_client.py` through `tests/workflow_harness.py` and the fakes in `tests/fakes/`. `tests/workflow_yaml.py` reads the workflows.
- Preview guardrails: `.github/ci/preview.py select` fails a PR that changes behaviour inputs (`BEHAVIOUR_INPUTS`, and workflows under `WORKFLOW_DIRECTORY` whose base or head content calls `PLATFORM_WORKFLOWS`) and stack configuration (`opentofu-stacks.json`, `modules/`, or a root main or the test merge's registry names) together ("land the policy change first"). The `fork-notice` job in `opentofu-preview.yml` comments on fork PRs; it stays credential-free with no checkout. Tests: `PolicyFirstPreviewTests` in `tests/test_stack_preview.py`, and the policy-first and fork tests in `tests/test_sample_client.py`.
- Local plans: `scripts/local-plan.sh` reads unexported plan variables from the credential profile's plan GitHub environment (`tofu-plan` for built-ins) with `gh`, then runs `op run --environment` into its `--loaded` stage, `with-stack-credentials.sh`, its `--plan` stage (the private plan) and `post_merge_plan.py local`. The internal stages take everything that decides what runs as arguments, run under `env -u BASH_ENV -u SHELLOPTS`, and refuse to run without the outer stage's `LOCAL_PLAN_STAGE` marker. Point operators to it whenever they need a plan outside CI, in place of reading 1Password env files. Tests: `tests/test_local_plan.py`, with the fake `op`'s `FAKE_OP_SESSION` states and `FAKE_OP_EXTRA` values, and the fake `gh`'s `FAKE_GH_REPOSITORY`.
- Tests: `tests/`. `tests/registry_fixture.py` points the CI code at a temporary stack registry and the fixture client config.

Run the tests:

```sh
PATH=/opt/homebrew/bin:$PATH python3 -m unittest discover -s tests
bash scripts/check-opentofu.sh
bash tests/check-private-tofu-plan.sh
```

The code must run on Python 3.9, and the shell scripts need bash 5.
