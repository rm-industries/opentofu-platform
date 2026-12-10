# OpenTofu platform

Reusable OpenTofu workflows, policy and modules that RM Industries client infrastructure repositories pin by release tag.

The platform holds the shared CI code that turns a client's OpenTofu plans into reviewed applies:

- stack selection and credential loading for each registered stack (`.github/ci/stacks.py`, `with-stack-credentials.sh`)
- PR previews, merge approval and the post-merge plan (`preview.py`, `merge_approval.py`, `post_merge_plan.py`)
- plan rendering, fingerprinting and the reviewed-plan policy (`scripts/plan_rendering.py`, `plan_fingerprint.py`, `reviewed_plan.py`)
- the stack-profile ownership table (`scripts/stack_profiles.py`)
- adoption imports (`scripts/import-reviewed-resources.sh`) and the bootstrap helper (`scripts/bootstrap/`)
- the `github-repository` module

The trusted workflows that run this code arrive as reusable workflows in platform#2. Until then, a client repository copies the code.

## Client configuration

A client repository describes itself in `opentofu-client.json`, beside its stack registry `opentofu-stacks.json`. Set `OPENTOFU_CLIENT_CONFIG` to read it from another path.

```json
{
  "zone": "example.com",
  "website": {
    "repository": "example-org.github.io",
    "pages_project": "example-site"
  }
}
```

| Field | Used by | Meaning |
| --- | --- | --- |
| `zone` | `cloudflare-zone`, `website-hosting` | The Cloudflare zone. The zone profile owns its apex SPF and null MX records and `_dmarc`. The hosting profile owns the apex and `www` website records. |
| `website.repository` | `website-hosting` | The GitHub repository whose `production` environment receives the Pages deploy token. |
| `website.pages_project` | `website-hosting` | The Cloudflare Pages project and its custom domains. |

Every field is optional. When a field is missing, or the file is, no profile owns the resources that field names, so their plans are blocked. A field of the wrong type is an error. The `github-repositories` profile doesn't read the file. platform#4 replaces this file with the full client manifest.

## Bootstrap

`scripts/bootstrap/wizard.sh` walks an operator through creating a client's state bucket, Cloudflare tokens, GitHub Apps, 1Password items and GitHub environments. It reads the client from environment variables. Each has a neutral default:

| Variable | Default |
| --- | --- |
| `BOOTSTRAP_ORGANIZATION` | `example-org` |
| `BOOTSTRAP_CODE`, the short code in App and vault item names | `EX` |
| `BOOTSTRAP_VAULT_NAME` | the organization |
| `BOOTSTRAP_VAULT_ID` | none: required |
| `BOOTSTRAP_STATE_BUCKET` | `<organization>-opentofu-state` |
| `BOOTSTRAP_CLOUDFLARE_ACCOUNT_ID`, `BOOTSTRAP_CLOUDFLARE_ZONE_ID` | none: asked for, or saved by earlier stages |
| `BOOTSTRAP_ZONE` | `example.com` |

## Development

```sh
python3 -m unittest discover -s tests   # Python 3.9 or newer, bash 5
bash scripts/check-opentofu.sh          # tofu fmt, and validate and test each module
bash tests/check-private-tofu-plan.sh   # OpenTofu from .opentofu-version, and jq
```

This repository is public. Client repositories consume it, and nothing flows back, so fixtures use only `example.com`, `example-org` and `example-site`. CI fails on a real email address, and gitleaks scans every pull request. When code comes over from a client repository, run `tests/test_no_client_data.py` locally with `CLIENT_DATA_DENYLIST` set to that client's names and IDs.

Pull requests must pass the **Formatting and OpenTofu**, **Unit tests** and **Secret scanning** checks.
