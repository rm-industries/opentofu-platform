# This stack owns the zone's dynamic redirect phase entrypoint. Any other
# dynamic redirect for the zone belongs in this ruleset.
#
# The rules are written as literals, with no variable or local references, so
# the plan records them as a constant. The apply policy needs that constant to
# tell the provider-computed rule fields (such as logging) from configured ones;
# without it, the plan's unknown rule fields block the apply.
resource "cloudflare_ruleset" "redirects" {
  zone_id     = var.cloudflare_zone_id
  kind        = "zone"
  phase       = "http_request_dynamic_redirect"
  name        = "Website redirects"
  description = "Redirects for the example.com website"

  rules = [{
    ref         = "apex_to_www"
    description = "Redirect the bare domain to www, keeping the path and query string"
    enabled     = true
    expression  = "http.host eq \"example.com\""
    action      = "redirect"
    action_parameters = {
      from_value = {
        status_code           = 301
        preserve_query_string = true
        target_url = {
          expression = "concat(\"https://www.example.com\", http.request.uri.path)"
        }
      }
    }
  }]
}
