terraform {
  required_version = "= {{opentofu_version}}"

  required_providers {
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "5.30.0"
    }
    github = {
      source  = "integrations/github"
      version = "6.13.0"
    }
  }

  backend "s3" {
    bucket                      = "{{state_bucket}}"
    key                         = "website/{{domain}}/terraform.tfstate"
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

# The Cloudflare provider reads CLOUDFLARE_API_TOKEN from the environment.
provider "github" {
  owner = "{{organization}}"

  app_auth {
    id              = var.github_app_id
    installation_id = var.github_app_installation_id
    pem_file        = var.github_app_private_key
  }
}

variable "shared_state_passphrase" {
  type      = string
  sensitive = true
}

variable "cloudflare_account_id" {
  type = string
}

# The zone's website records and redirect rule use the zone ID.
variable "cloudflare_zone_id" {
  type = string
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

locals {
  # The website repository, adopted by the GitHub repositories stack.
  website_repository = "{{website_repository}}"

  # www serves the site; the bare domain redirects to it.
  website_domain = "{{domain}}"
}
