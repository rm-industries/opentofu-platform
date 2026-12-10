terraform {
  required_providers {
    github = {
      source = "integrations/github"
    }
  }
}

variable "repository" {
  description = "GitHub settings for a single repository."
  type = object({
    name                        = string
    visibility                  = string
    description                 = optional(string)
    is_template                 = optional(bool)
    topics                      = optional(set(string))
    homepage_url                = optional(string)
    has_issues                  = optional(bool)
    has_projects                = optional(bool)
    has_wiki                    = optional(bool)
    has_discussions             = optional(bool)
    has_downloads               = optional(bool)
    allow_merge_commit          = optional(bool)
    allow_squash_merge          = optional(bool)
    allow_rebase_merge          = optional(bool)
    allow_auto_merge            = optional(bool)
    allow_update_branch         = optional(bool)
    delete_branch_on_merge      = optional(bool)
    merge_commit_message        = optional(string)
    merge_commit_title          = optional(string)
    squash_merge_commit_message = optional(string)
    squash_merge_commit_title   = optional(string)
  })

  validation {
    condition     = contains(["private", "public"], var.repository.visibility)
    error_message = "Repository visibility must be private or public."
  }
}

resource "github_repository" "this" {
  name                        = var.repository.name
  visibility                  = var.repository.visibility
  description                 = var.repository.description
  is_template                 = var.repository.is_template
  topics                      = var.repository.topics
  homepage_url                = var.repository.homepage_url
  has_issues                  = var.repository.has_issues
  has_projects                = var.repository.has_projects
  has_wiki                    = var.repository.has_wiki
  has_discussions             = var.repository.has_discussions
  has_downloads               = var.repository.has_downloads
  allow_merge_commit          = var.repository.allow_merge_commit
  allow_squash_merge          = var.repository.allow_squash_merge
  allow_rebase_merge          = var.repository.allow_rebase_merge
  allow_auto_merge            = var.repository.allow_auto_merge
  allow_update_branch         = var.repository.allow_update_branch
  delete_branch_on_merge      = var.repository.delete_branch_on_merge
  merge_commit_message        = var.repository.merge_commit_message
  merge_commit_title          = var.repository.merge_commit_title
  squash_merge_commit_message = var.repository.squash_merge_commit_message
  squash_merge_commit_title   = var.repository.squash_merge_commit_title

}

output "name" {
  description = "The repository name, for resources that belong to the repository."
  value       = github_repository.this.name
}
