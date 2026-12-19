variable "default_branch_protection" {
  description = "Opt in to default-branch protection and optionally require named GitHub Actions checks."
  type = object({
    github_actions_checks = optional(set(string), [])
    require_up_to_date    = optional(bool, true)
  })
  default = null
}

locals {
  github_actions_app_id = 15368
}

resource "github_repository_ruleset" "default_branch" {
  count = var.default_branch_protection == null ? 0 : 1

  name        = "Default branch protection"
  repository  = github_repository.this.name
  target      = "branch"
  enforcement = "active"

  conditions {
    ref_name {
      include = ["~DEFAULT_BRANCH"]
      exclude = []
    }
  }

  rules {
    deletion         = true
    non_fast_forward = true

    pull_request {
      allowed_merge_methods           = ["merge", "squash", "rebase"]
      required_approving_review_count = 0
    }

    dynamic "required_status_checks" {
      for_each = length(var.default_branch_protection.github_actions_checks) > 0 ? [var.default_branch_protection.github_actions_checks] : []

      content {
        strict_required_status_checks_policy = var.default_branch_protection.require_up_to_date

        dynamic "required_check" {
          for_each = required_status_checks.value

          content {
            context        = required_check.value
            integration_id = local.github_actions_app_id
          }
        }
      }
    }
  }
}
