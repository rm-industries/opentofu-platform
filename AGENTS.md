# Agent notes

This repository is public. Never add a client's names, domains, account, zone, App or installation IDs, or real email addresses. Fixtures use `example.com`, `example-org` and `example-site`. When bringing code over from a client repository, run `tests/test_no_client_data.py` with `CLIENT_DATA_DENYLIST` set to that client's names and IDs.

- Policy: `.github/ci/plan_policy.py` (rollout policy) and `scripts/reviewed_plan.py` (per-change classification and unknown values).
- Profiles: `scripts/stack_profiles.py`, one `StackProfile` per credential profile. Credential environments are in `.github/ci/credential-profiles.json`.
- Client config: `opentofu-client.json` in the client repository, read by `stack_profiles.client_config()`. The shape is in the README. The test fixture is `tests/fixtures/opentofu-client.json`.
- Client manifest: `scripts/client_manifest.py` holds its schema, validator, naming defaults and naming check, the only place the defaults live. The README's "Client manifest" section lists each field, default and rule. The fixture is `tests/fixtures/client-manifest.json`.
- Bootstrap: `scripts/bootstrap/`, reading every name from the client manifest (`--manifest PATH` or `BOOTSTRAP_MANIFEST`). Never hard-code a name there. Dry-run goldens are in `tests/fixtures/bootstrap-dry-run/`; regenerate them with `BOOTSTRAP_UPDATE_GOLDEN=1` and review the diff.
- Workflows: `.github/workflows/opentofu-*.yml`, reusable. Each starts with a `platform` job that resolves the called commit from the OIDC token, and the other jobs run the CI code from `.opentofu-platform`, a checkout of that commit. The scripts read the client from the working directory, or `OPENTOFU_CLIENT_ROOT`.
- Sample client: `examples/client`, run end to end by `tests/test_sample_client.py` through `tests/workflow_harness.py` and the fakes in `tests/fakes/`. `tests/workflow_yaml.py` reads the workflows.
- Tests: `tests/`. `tests/registry_fixture.py` points the CI code at a temporary stack registry and the fixture client config.

Run the tests:

```sh
PATH=/opt/homebrew/bin:$PATH python3 -m unittest discover -s tests
bash scripts/check-opentofu.sh
bash tests/check-private-tofu-plan.sh
```

The code must run on Python 3.9, and the shell scripts need bash 5.
