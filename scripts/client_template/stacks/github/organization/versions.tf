terraform {
  required_version = "= {{opentofu_version}}"

  required_providers {
    github = {
      source  = "integrations/github"
      version = "6.13.0"
    }
  }

  backend "s3" {
    bucket                      = "{{state_bucket}}"
    key                         = "github/organization/terraform.tfstate"
    use_lockfile                = true
    use_path_style              = true
    skip_credentials_validation = true
    skip_metadata_api_check     = true
    skip_region_validation      = true
    skip_requesting_account_id  = true
    skip_s3_checksum            = true
  }

  encryption {
    key_provider "pbkdf2" "shared" {
      passphrase = var.shared_state_passphrase
    }

    method "aes_gcm" "shared" {
      keys = key_provider.pbkdf2.shared
    }

    state {
      method   = method.aes_gcm.shared
      enforced = true
    }

    plan {
      method   = method.aes_gcm.shared
      enforced = true
    }
  }
}

variable "github_app_id" {
  type      = string
  ephemeral = true
}

variable "github_app_installation_id" {
  type      = string
  ephemeral = true
}

variable "github_app_private_key" {
  type      = string
  sensitive = true
  ephemeral = true
}

variable "shared_state_passphrase" {
  type      = string
  sensitive = true
}

# The organization's billing email. The provider requires it and sends it on every update. It comes from the
# ORGANIZATION_BILLING_EMAIL variable on the tofu-plan and tofu-apply GitHub environments, which the loader maps
# for this stack only, and is never committed.
variable "billing_email" {
  type      = string
  nullable  = false
  sensitive = true

  validation {
    condition     = can(regex("^[^@[:space:]]+@[^@[:space:]]+$", var.billing_email))
    error_message = "Set ORGANIZATION_BILLING_EMAIL to the organization's billing email."
  }
}
