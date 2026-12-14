provider "github" {
  owner = "{{organization}}"

  app_auth {
    id              = var.github_app_id
    installation_id = var.github_app_installation_id
    pem_file        = var.github_app_private_key
  }
}

# This repository. It exists before its first plan, so imports.txt adopts it. The settings are GitHub's defaults
# for a new repository, so the adoption plans zero changes: change them afterwards in a reviewed PR.
resource "github_repository" "infrastructure" {
  name                        = "{{infrastructure_repository}}"
  visibility                  = "public"
  is_template                 = false
  topics                      = []
  has_issues                  = true
  has_projects                = true
  has_wiki                    = true
  has_discussions             = false
  allow_auto_merge            = false
  allow_merge_commit          = true
  allow_rebase_merge          = true
  allow_squash_merge          = true
  allow_update_branch         = false
  delete_branch_on_merge      = false
  merge_commit_message        = "PR_TITLE"
  merge_commit_title          = "MERGE_MESSAGE"
  squash_merge_commit_message = "COMMIT_MESSAGES"
  squash_merge_commit_title   = "COMMIT_OR_PR_TITLE"
}
