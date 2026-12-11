# The website's DNS records. The zone stack owns the zone's settings, DNSSEC and
# its email records (SPF TXT, null MX and DMARC); this stack owns only these.

# www is the canonical host: it serves the Cloudflare Pages project.
resource "cloudflare_dns_record" "www" {
  zone_id = var.cloudflare_zone_id
  name    = "www.${local.website_domain}"
  type    = "CNAME"
  content = cloudflare_pages_project.website.subdomain
  proxied = true
  ttl     = 1
  comment = "Website: the Cloudflare Pages project"
}

# Pages serves www. The record exists first, so Pages verifies the domain
# against it instead of creating its own.
resource "cloudflare_pages_domain" "www" {
  account_id   = var.cloudflare_account_id
  project_name = cloudflare_pages_project.website.name
  name         = "www.${local.website_domain}"

  depends_on = [cloudflare_dns_record.www]
}

# The bare domain only redirects to www (see redirect.tf) and isn't attached to
# Pages. 192.0.2.1 is a reserved documentation address (RFC 5737), so nothing is
# behind it and the apex never reaches an origin. Proxying makes the redirect
# rule run.
resource "cloudflare_dns_record" "apex" {
  zone_id = var.cloudflare_zone_id
  name    = local.website_domain
  type    = "A"
  content = "192.0.2.1"
  proxied = true
  ttl     = 1
  comment = "Website: redirect-only host, see the apex redirect rule"
}
