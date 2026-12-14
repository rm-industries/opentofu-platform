# Direct Upload project: no Git source and no build configuration, so only the
# website repository's reviewed CI publishes. The website's deploy job refuses a
# project with a source or another production branch.
resource "cloudflare_pages_project" "website" {
  account_id        = var.cloudflare_account_id
  name              = "{{pages_project}}"
  production_branch = "main"
}
