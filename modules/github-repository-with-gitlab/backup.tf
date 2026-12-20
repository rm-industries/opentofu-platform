variable "gitlab_backup" {
  description = "Private GitLab backup project. Set sync_enabled to false to keep the project and stop syncing."
  type = object({
    namespace_id = number
    name         = optional(string)
    path         = optional(string)
    sync_enabled = optional(bool, true)
  })
  default = null

  validation {
    condition     = var.gitlab_backup == null ? true : try(var.gitlab_backup.namespace_id > 0 && floor(var.gitlab_backup.namespace_id) == var.gitlab_backup.namespace_id, false)
    error_message = "A GitLab backup requires a positive integer namespace ID."
  }
}

resource "gitlab_project" "backup" {
  count = var.gitlab_backup == null ? 0 : 1

  namespace_id     = var.gitlab_backup.namespace_id
  name             = coalesce(var.gitlab_backup.name, var.repository.name)
  path             = coalesce(var.gitlab_backup.path, var.gitlab_backup.name, var.repository.name)
  visibility_level = "private"

  lifecycle {
    prevent_destroy = true
    # Project descriptions may be maintained directly in GitLab.
    ignore_changes = [description]
  }
}

resource "github_actions_variable" "gitlab_repository_url" {
  count = length(gitlab_project.backup)

  repository    = github_repository.this.name
  variable_name = "GITLAB_REPOSITORY_URL"
  value         = var.gitlab_backup.sync_enabled ? gitlab_project.backup[0].http_url_to_repo : ""

  lifecycle {
    precondition {
      condition     = !var.gitlab_backup.sync_enabled || can(regex("^https://[a-zA-Z0-9.-]+/[a-zA-Z0-9_./-]+\\.git$", gitlab_project.backup[0].http_url_to_repo))
      error_message = "The GitLab backup clone URL must be a credential-free HTTPS Git repository URL."
    }
  }
}
