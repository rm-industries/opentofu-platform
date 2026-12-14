# The domain sends and receives no email, so nobody can send mail as it. If the domain starts using email,
# replace these records with the mail provider's SPF, MX and DMARC values.

resource "cloudflare_dns_record" "spf" {
  zone_id = var.cloudflare_zone_id
  name    = "example.com"
  type    = "TXT"
  content = "\"v=spf1 -all\""
  proxied = false
  ttl     = 1

  lifecycle {
    prevent_destroy = true
  }
}

# Null MX (RFC 7505): the domain accepts no mail.
resource "cloudflare_dns_record" "null_mx" {
  zone_id  = var.cloudflare_zone_id
  name     = "example.com"
  type     = "MX"
  content  = "."
  proxied  = false
  ttl      = 1
  priority = 0

  lifecycle {
    prevent_destroy = true
  }
}

resource "cloudflare_dns_record" "dmarc" {
  zone_id = var.cloudflare_zone_id
  name    = "_dmarc.example.com"
  type    = "TXT"
  content = "\"v=DMARC1; p=reject;\""
  proxied = false
  ttl     = 1

  lifecycle {
    prevent_destroy = true
  }
}
