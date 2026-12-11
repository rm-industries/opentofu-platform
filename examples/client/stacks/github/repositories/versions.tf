terraform {
  required_version = "= 1.13.11"

  required_providers {
    github = {
      source  = "integrations/github"
      version = "6.13.0"
    }
  }

  backend "s3" {
    bucket                      = "example-org-opentofu-state"
    key                         = "github/repositories/terraform.tfstate"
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
