# Cloudflare's API name for the dashboard's "Cloudflare Pages Edit" permission.
data "cloudflare_account_api_token_permission_groups_list" "pages_write" {
  account_id = var.cloudflare_account_id
  name       = "Pages Write"

  lifecycle {
    postcondition {
      condition     = length(self.result) == 1
      error_message = "Expected exactly one Cloudflare permission group named Pages Write."
    }
  }
}

# The website's deploy credential. OpenTofu owns it from creation through
# rotation: the value lives only in encrypted state and goes straight into the
# GitHub environment secret below, never into 1Password. It has no expiry.
# Rotate it in a reviewed PR with the delete opt-in: see the README.
resource "cloudflare_account_token" "pages_deploy" {
  account_id = var.cloudflare_account_id
  name       = "example-org website Pages deploy"

  policies = [{
    effect            = "allow"
    permission_groups = [{ id = data.cloudflare_account_api_token_permission_groups_list.pages_write.result[0].id }]
    resources         = jsonencode({ "com.cloudflare.api.account.${var.cloudflare_account_id}" = "*" })
  }]
}
