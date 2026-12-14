terraform {
  required_version = "= {{opentofu_version}}"

  required_providers {
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "5.30.0"
    }
  }

  backend "s3" {
    bucket                      = "{{state_bucket}}"
    key                         = "cloudflare/zone/{{domain}}/terraform.tfstate"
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

variable "shared_state_passphrase" {
  type      = string
  sensitive = true
}

# The zone's ID comes from the CLOUDFLARE_ZONE_ID variable on the tofu-plan and tofu-apply GitHub environments.
variable "cloudflare_zone_id" {
  type = string
}
