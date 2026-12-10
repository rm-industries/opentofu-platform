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

resource "github_actions_environment_secret" "cloudflare_api_token" {
  repository  = github_repository_environment.production.repository
  environment = github_repository_environment.production.environment
  secret_name = "CLOUDFLARE_API_TOKEN"
  value       = cloudflare_account_token.pages_deploy.value
}
