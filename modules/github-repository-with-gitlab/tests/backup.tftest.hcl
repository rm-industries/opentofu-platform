mock_provider "github" {}
mock_provider "gitlab" {
  mock_resource "gitlab_project" {
    defaults = {
      http_url_to_repo = "https://example.com/example-org/backup.git"
    }
  }
}


variables {
  repository = {
    name       = "source"
    visibility = "public"
  }
}

run "backup_requires_opt_in" {
  command = plan

  assert {
    condition     = length(gitlab_project.backup) == 0 && length(github_actions_variable.gitlab_repository_url) == 0
    error_message = "A GitHub repository without backup configuration must not create a GitLab project or sync variable."
  }
}

run "backup_creates_private_destination_and_sync_url" {
  command = plan

  variables {
    gitlab_backup = {
      namespace_id = 42
      name         = "backup-project"
      path         = "backup"
    }
  }

  assert {
    condition = (
      github_repository.this.visibility == "public" &&
      gitlab_project.backup[0].visibility_level == "private" &&
      gitlab_project.backup[0].namespace_id == 42 &&
      gitlab_project.backup[0].name == "backup-project" &&
      gitlab_project.backup[0].path == "backup"
    )
    error_message = "An opted-in repository must create a private project in the selected namespace, using the configured name and path."
  }

  assert {
    condition = (
      github_actions_variable.gitlab_repository_url[0].repository == "source" &&
      github_actions_variable.gitlab_repository_url[0].variable_name == "GITLAB_REPOSITORY_URL" &&
      github_actions_variable.gitlab_repository_url[0].value == "https://example.com/example-org/backup.git"
    )
    error_message = "The source repository must receive the GitLab project's HTTPS clone URL."
  }
}

run "disabling_sync_keeps_the_project" {
  command = plan

  variables {
    gitlab_backup = {
      namespace_id = 42
      sync_enabled = false
    }
  }

  assert {
    condition = (
      gitlab_project.backup[0].name == "source" &&
      gitlab_project.backup[0].path == "source" &&
      github_actions_variable.gitlab_repository_url[0].value == ""
    )
    error_message = "Disabling sync must retain the backup project and set an empty repository URL to override inherited values."
  }
}

run "unsafe_clone_url_cannot_enable_sync" {
  command = plan

  variables {
    gitlab_backup = {
      namespace_id = 42
    }
  }

  override_resource {
    target = gitlab_project.backup
    values = {
      http_url_to_repo = "https://fixture@example.com/example-org/backup.git"
    }
  }

  expect_failures = [github_actions_variable.gitlab_repository_url]
}

run "backup_requires_explicit_destination_namespace" {
  command = plan

  variables {
    gitlab_backup = {
      namespace_id = null
    }
  }

  expect_failures = [var.gitlab_backup]
}
