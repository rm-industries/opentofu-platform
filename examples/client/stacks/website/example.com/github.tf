# Only merged website code on main can use the deploy credentials.
resource "github_repository_environment" "production" {
  repository  = local.website_repository
  environment = "production"

  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "main" {
  repository     = github_repository_environment.production.repository
  environment    = github_repository_environment.production.environment
  branch_pattern = "main"
}

# The names the website's deploy job reads.
resource "github_actions_environment_secret" "cloudflare_account_id" {
  repository  = github_repository_environment.production.repository
  environment = github_repository_environment.production.environment
  secret_name = "CLOUDFLARE_ACCOUNT_ID"
  value       = var.cloudflare_account_id
}

# The website deploy token, which RM's control plane creates; this repository
# never creates a Cloudflare token. The secret takes the token sealed with the
# production environment's public key, so only GitHub can decrypt it and the
# plan never needs the token. Every apply sends this ciphertext, including
# after an out-of-band change to the secret.
#
# Seal the token without storing it, and replace both placeholders below with
# its output and the public key's ID in a reviewed PR; the plan refuses the
# placeholders. Do the same to rotate the token, or after GitHub rotates the
# environment's public key:
#   gh secret set CLOUDFLARE_API_TOKEN --no-store --env production --repo example-org/example-org.github.io
#   gh api repos/example-org/example-org.github.io/environments/production/secrets/public-key --jq .key_id
# Never use a plain value, plaintext_value or ignore_changes here: the Stack
# guards check refuses them (see tests/test_stack_guards.py).
locals {
  cloudflare_api_token_ciphertext = "PLACEHOLDER/SEALED/TOKEN"
  cloudflare_api_token_key_id     = "PLACEHOLDER-KEY-ID"
}

resource "github_actions_environment_secret" "cloudflare_api_token" {
  repository      = github_repository_environment.production.repository
  environment     = github_repository_environment.production.environment
  secret_name     = "CLOUDFLARE_API_TOKEN"
  value_encrypted = local.cloudflare_api_token_ciphertext
  key_id          = local.cloudflare_api_token_key_id

  lifecycle {
    precondition {
      condition     = can(regex("^[0-9]+$", local.cloudflare_api_token_key_id))
      error_message = "Seal the website deploy token and replace the placeholder locals above with its ciphertext and the public key's ID."
    }
  }
}
