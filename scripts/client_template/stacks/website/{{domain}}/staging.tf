# The non-production site, {{staging_host}}.{{domain}}: a second Direct Upload
# Pages project, deployed only from the {{staging_branch}} branch through the
# {{staging_environment}} environment, behind zone-level Cloudflare Access.
# Only the people in var.access_emails, and requests carrying the service
# token below, get through.
#
# Access gates only {{staging_host}}.{{domain}}. The project's own pages.dev
# address isn't on the zone, so this gate doesn't cover it.

resource "cloudflare_pages_project" "staging" {
  account_id        = var.cloudflare_account_id
  name              = "{{staging_pages_project}}"
  production_branch = "{{staging_branch}}"
}

resource "cloudflare_dns_record" "staging" {
  zone_id = var.cloudflare_zone_id
  name    = "{{staging_host}}.${local.website_domain}"
  type    = "CNAME"
  content = cloudflare_pages_project.staging.subdomain
  proxied = true
  ttl     = 1
  comment = "Website: the non-production Pages project, behind Access"
}

resource "cloudflare_pages_domain" "staging" {
  account_id   = var.cloudflare_account_id
  project_name = cloudflare_pages_project.staging.name
  name         = "{{staging_host}}.${local.website_domain}"

  depends_on = [cloudflare_dns_record.staging]
}

# Only the {{staging_branch}} branch can use this environment's deploy and
# Access credentials.
resource "github_repository_environment" "staging" {
  repository  = local.website_repository
  environment = "{{staging_environment}}"

  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "staging" {
  repository     = github_repository_environment.staging.repository
  environment    = github_repository_environment.staging.environment
  branch_pattern = "{{staging_branch}}"
}

resource "github_actions_environment_secret" "staging_cloudflare_account_id" {
  repository  = github_repository_environment.staging.repository
  environment = github_repository_environment.staging.environment
  secret_name = "CLOUDFLARE_ACCOUNT_ID"
  value       = var.cloudflare_account_id
}

# The same website deploy token as production, sealed with this environment's
# own public key. Seal it as github.tf describes, for this environment:
#   gh secret set CLOUDFLARE_API_TOKEN --no-store --env {{staging_environment}} --repo {{website_full_name}}
#   gh api repos/{{website_full_name}}/environments/{{staging_environment}}/secrets/public-key --jq .key_id
locals {
  staging_cloudflare_api_token_ciphertext = "PLACEHOLDER/SEALED/TOKEN"
  staging_cloudflare_api_token_key_id     = "PLACEHOLDER-KEY-ID"
}

resource "github_actions_environment_secret" "staging_cloudflare_api_token" {
  repository      = github_repository_environment.staging.repository
  environment     = github_repository_environment.staging.environment
  secret_name     = "CLOUDFLARE_API_TOKEN"
  value_encrypted = local.staging_cloudflare_api_token_ciphertext
  key_id          = local.staging_cloudflare_api_token_key_id

  lifecycle {
    precondition {
      condition     = can(regex("^[0-9]+$", local.staging_cloudflare_api_token_key_id))
      error_message = "Seal the website deploy token for the {{staging_environment}} environment and replace the placeholder locals above with its ciphertext and the public key's ID."
    }
  }
}

# The people who may open the site. The list is sensitive, so previews show
# only that it changed: set TF_VAR_access_emails, a JSON list, in both
# 1Password Environments.
variable "access_emails" {
  type      = list(string)
  sensitive = true

  validation {
    condition     = length(var.access_emails) > 0
    error_message = "List at least one email that may open the non-production site."
  }
}

# For automated checks of the site: send its client ID and secret as the
# CF-Access-Client-Id and CF-Access-Client-Secret headers.
resource "cloudflare_zero_trust_access_service_token" "staging" {
  zone_id = var.cloudflare_zone_id
  name    = "{{staging_pages_project}} CI"
}

# The website's CI reads the token's credentials from the {{staging_environment}}
# environment, so nobody handles them: they live only in state and GitHub.
resource "github_actions_environment_secret" "staging_access_client_id" {
  repository  = github_repository_environment.staging.repository
  environment = github_repository_environment.staging.environment
  secret_name = "CF_ACCESS_CLIENT_ID"
  value       = cloudflare_zero_trust_access_service_token.staging.client_id
}

resource "github_actions_environment_secret" "staging_access_client_secret" {
  repository  = github_repository_environment.staging.repository
  environment = github_repository_environment.staging.environment
  secret_name = "CF_ACCESS_CLIENT_SECRET"
  value       = cloudflare_zero_trust_access_service_token.staging.client_secret
}

# Cloudflare keeps reusable Access policies on the account. The platform's
# policy accepts them only while this application is the one using them.
resource "cloudflare_zero_trust_access_policy" "staging_allow" {
  account_id = var.cloudflare_account_id
  name       = "{{staging_pages_project}} reviewers"
  decision   = "allow"
  include    = [for email in var.access_emails : { email = { email = email } }]
}

resource "cloudflare_zero_trust_access_policy" "staging_service" {
  account_id = var.cloudflare_account_id
  name       = "{{staging_pages_project}} CI"
  decision   = "non_identity"
  include    = [{ service_token = { token_id = cloudflare_zero_trust_access_service_token.staging.id } }]
}

resource "cloudflare_zero_trust_access_application" "staging" {
  zone_id          = var.cloudflare_zone_id
  name             = "{{staging_pages_project}}"
  type             = "self_hosted"
  domain           = "{{staging_host}}.${local.website_domain}"
  session_duration = "24h"

  policies = [
    { id = cloudflare_zero_trust_access_policy.staging_allow.id, precedence = 1 },
    { id = cloudflare_zero_trust_access_policy.staging_service.id, precedence = 2 },
  ]
}
