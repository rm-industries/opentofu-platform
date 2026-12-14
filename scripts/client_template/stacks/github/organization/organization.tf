provider "github" {
  owner = "{{organization}}"

  app_auth {
    id              = var.github_app_id
    installation_id = var.github_app_installation_id
    pem_file        = var.github_app_private_key
  }
}

# The organization's settings as they were when the stack was adopted, so the import plans zero changes. The stack
# never creates them (the policy blocks it): imports.txt adopts them before the first plan.
# Unset profile fields (blog, company, email, location, twitter_username and an empty description) stay out
# of the configuration: the provider reads them back as empty strings, which match an unset value.
resource "github_organization_settings" "this" {
  billing_email = var.billing_email
  name          = "{{display_name}}"

  default_repository_permission           = "read"
  has_organization_projects               = true
  has_repository_projects                 = true
  members_can_create_repositories         = true
  members_can_create_public_repositories  = true
  members_can_create_private_repositories = true
  # GitHub Enterprise only. The provider never sends it for this organization and reads it back as false.
  members_can_create_internal_repositories = false
  members_can_create_pages                 = true
  members_can_create_public_pages          = true
  members_can_create_private_pages         = true
  members_can_fork_private_repositories    = false
  web_commit_signoff_required              = false

  # Supply-chain checks for every new repository.
  dependabot_alerts_enabled_for_new_repositories           = true
  dependabot_security_updates_enabled_for_new_repositories = true
  dependency_graph_enabled_for_new_repositories            = true

  advanced_security_enabled_for_new_repositories               = false
  secret_scanning_enabled_for_new_repositories                 = false
  secret_scanning_push_protection_enabled_for_new_repositories = false

  lifecycle {
    # Destroying this resource doesn't leave the settings alone: the provider resets the organization's billing
    # email to email@example.com. Remove it from state instead.
    prevent_destroy = true
  }
}
