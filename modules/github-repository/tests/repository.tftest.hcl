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
