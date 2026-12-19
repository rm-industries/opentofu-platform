mock_provider "github" {}

variables {
  repository = {
    name       = "source"
    visibility = "private"
  }
}

run "name_and_visibility_are_passed_through" {
  command = plan

  assert {
    condition     = github_repository.this.name == "source" && github_repository.this.visibility == "private"
    error_message = "The repository must use the declared name and visibility."
  }
}

run "pages_are_left_to_github_repository_pages" {
  command = plan

  assert {
    condition     = length(github_repository.this.pages) == 0
    error_message = "The repository must not declare the deprecated pages block; GitHub Pages is its own resource."
  }
}

run "visibility_must_be_public_or_private" {
  command = plan

  variables {
    repository = {
      name       = "source"
      visibility = "internal"
    }
  }

  expect_failures = [var.repository]
}

run "protection_is_opt_in" {
  command = plan
  assert {
    condition     = length(github_repository_ruleset.default_branch) == 0
    error_message = "Existing repositories must keep their current branch policy."
  }
}

run "protect_without_checks" {
  command = plan
  variables {
    default_branch_protection = {}
  }
  assert {
    condition = (
      one(github_repository_ruleset.default_branch[0].conditions).ref_name[0].include == tolist(["~DEFAULT_BRANCH"]) &&
      one(github_repository_ruleset.default_branch[0].rules).deletion &&
      one(github_repository_ruleset.default_branch[0].rules).non_fast_forward &&
      length(one(github_repository_ruleset.default_branch[0].rules).required_status_checks) == 0
    )
    error_message = "Protection must target the default branch without requiring checks by default."
  }
}

run "require_actions_checks" {
  command = plan
  variables {
    default_branch_protection = { github_actions_checks = ["build", "test"] }
  }
  assert {
    condition = alltrue([
      for checks in one(github_repository_ruleset.default_branch[0].rules).required_status_checks :
      checks.strict_required_status_checks_policy &&
      toset([for check in checks.required_check : check.context if check.integration_id == 15368]) == toset(["build", "test"])
    ]) && length(one(github_repository_ruleset.default_branch[0].rules).required_status_checks) == 1
    error_message = "Named checks must come from GitHub Actions and require an up-to-date branch."
  }
}
