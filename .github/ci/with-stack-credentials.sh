#!/usr/bin/env bash
# Load one role's credentials from the selected source, then run the command.
# Usage: with-stack-credentials.sh read|write command [args...]
set -euo pipefail

fail() {
  echo "$1" >&2
  exit 1
}

require() {
  local name
  for name in "$@"; do
    [[ -n "${!name:-}" ]] || fail "Missing $name. Check the selected credential source and GitHub environment."
  done
}

case "${CREDENTIAL_SOURCE:-}" in
  onepassword-service-account) unset OPENTOFU_CREDENTIALS ;;
  github-environment) unset OP_SERVICE_ACCOUNT_TOKEN ;;
  *) fail 'Unsupported credential source.' ;;
esac

loaded=false
stage=${1:-}
if [[ "$stage" == loaded || "$stage" == mapped ]]; then
  loaded=true
  shift
fi
role=${1:-}
[[ "$role" == read || "$role" == write ]] || fail 'Expected the credential role read or write.'
profile=${CREDENTIAL_PROFILE:-}
(( $# > 1 )) || fail 'Expected a command to run with the loaded credentials.'
[[ -n "${STACK_ID:-}" ]] || fail 'Missing STACK_ID. The workflow must name the registered stack.'

# Values each 1Password Environment supplies, and the variables derived from them.
environment_values=(
  B2_STATE_ACCESS_KEY_ID B2_STATE_SECRET_ACCESS_KEY
  R2_STATE_ACCESS_KEY_ID R2_STATE_SECRET_ACCESS_KEY TOFU_STATE_PASSPHRASE CLOUDFLARE_API_TOKEN
  GITHUB_APP_ID GITHUB_APP_INSTALLATION_ID GITHUB_APP_PRIVATE_KEY_PEM
)
derived_values=(
  AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_SECURITY_TOKEN AWS_PROFILE
  AWS_SHARED_CREDENTIALS_FILE AWS_CONFIG_FILE AWS_ENDPOINT_URL AWS_ENDPOINT_URL_S3 AWS_REGION AWS_DEFAULT_REGION
  TF_VAR_state_passphrase TF_VAR_shared_state_passphrase TF_VAR_github_app_id TF_VAR_github_app_installation_id TF_VAR_github_app_private_key
  GH_TOKEN GITHUB_TOKEN
)

if [[ -n "${B2_STATE_ENDPOINT:-}" || -n "${B2_STATE_REGION:-}" ]]; then
  require B2_STATE_ENDPOINT B2_STATE_REGION
  [[ -z "${R2_STATE_ENDPOINT:-}" ]] || fail 'Configure only one state endpoint.'
  [[ "$B2_STATE_ENDPOINT" =~ ^https://[A-Za-z0-9.-]+/?$ ]] || fail 'B2_STATE_ENDPOINT must be an HTTPS endpoint.'
  [[ "$B2_STATE_REGION" =~ ^[a-z0-9]+(-[a-z0-9]+)+$ ]] || fail 'Expected a B2_STATE_REGION such as us-west-004.'
  backend=B2
else
  require R2_STATE_ENDPOINT R2_STATE_REGION
  [[ "$R2_STATE_REGION" == auto ]] || fail 'R2_STATE_REGION must be auto for Cloudflare R2.'
  backend=R2
fi

if [[ "$loaded" == false ]]; then
  unset "${environment_values[@]}" "${derived_values[@]}"
  if [[ "$CREDENTIAL_SOURCE" == onepassword-service-account ]]; then
    require OP_SERVICE_ACCOUNT_TOKEN OP_ENVIRONMENT_ID
  fi
  exec python3 -I "$(dirname "$0")/provider_credentials.py" "$0" "$@"
fi
shift
unset OP_SERVICE_ACCOUNT_TOKEN GH_TOKEN GITHUB_TOKEN
if [[ "$stage" != mapped ]]; then unset GITLAB_TOKEN; fi

require TOFU_STATE_PASSPHRASE
if [[ "$backend" == B2 ]]; then
  require B2_STATE_ACCESS_KEY_ID B2_STATE_SECRET_ACCESS_KEY
  export AWS_ENDPOINT_URL_S3="$B2_STATE_ENDPOINT" AWS_REGION="$B2_STATE_REGION"
  export AWS_ACCESS_KEY_ID="$B2_STATE_ACCESS_KEY_ID" AWS_SECRET_ACCESS_KEY="$B2_STATE_SECRET_ACCESS_KEY"
else
  require R2_STATE_ACCESS_KEY_ID R2_STATE_SECRET_ACCESS_KEY
  export AWS_ENDPOINT_URL_S3="$R2_STATE_ENDPOINT" AWS_REGION=auto
  export AWS_ACCESS_KEY_ID="$R2_STATE_ACCESS_KEY_ID" AWS_SECRET_ACCESS_KEY="$R2_STATE_SECRET_ACCESS_KEY"
fi
export TF_VAR_shared_state_passphrase="$TOFU_STATE_PASSPHRASE"

unset TF_VAR_state_passphrase
if [[ "$stage" == mapped && "${STATE_PASSPHRASE_ALIAS:-}" == TF_VAR_state_passphrase ]]; then
  export TF_VAR_state_passphrase="$TOFU_STATE_PASSPHRASE"
fi
unset STATE_PASSPHRASE_ALIAS

load_github_app() {
  require GITHUB_APP_ID GITHUB_APP_INSTALLATION_ID GITHUB_APP_PRIVATE_KEY_PEM
  export TF_VAR_github_app_id="$GITHUB_APP_ID" TF_VAR_github_app_installation_id="$GITHUB_APP_INSTALLATION_ID"
  TF_VAR_github_app_private_key=$(python3 "$(dirname "$0")/github-app-pem.py" GITHUB_APP_PRIVATE_KEY_PEM)
  export TF_VAR_github_app_private_key
}

case "$profile" in
  cloudflare-zone)
    require CLOUDFLARE_API_TOKEN TF_VAR_cloudflare_zone_id
    export CLOUDFLARE_API_TOKEN
    unset TF_VAR_cloudflare_account_id
    ;;
  github-repositories)
    load_github_app
    unset CLOUDFLARE_API_TOKEN TF_VAR_cloudflare_zone_id TF_VAR_cloudflare_account_id
    ;;
  website-hosting)
    require CLOUDFLARE_API_TOKEN TF_VAR_cloudflare_account_id TF_VAR_cloudflare_zone_id
    load_github_app
    export CLOUDFLARE_API_TOKEN
    ;;
  *)
    [[ "$stage" == mapped ]] || fail 'Expected mapped provider credentials.'
    ;;
esac

# The organization settings stack needs the billing email, a non-secret variable on the plan and apply GitHub
# environments. No other stack receives it.
if [[ "$STACK_ID" == github-organization ]]; then
  [[ "$profile" == github-repositories ]] || fail 'The organization stack uses the github-repositories profile.'
  require ORGANIZATION_BILLING_EMAIL
  export TF_VAR_billing_email="$ORGANIZATION_BILLING_EMAIL"
elif [[ "$stage" != mapped ]]; then
  unset TF_VAR_billing_email
fi
unset ORGANIZATION_BILLING_EMAIL

unset B2_STATE_ACCESS_KEY_ID B2_STATE_SECRET_ACCESS_KEY
unset R2_STATE_ACCESS_KEY_ID R2_STATE_SECRET_ACCESS_KEY TOFU_STATE_PASSPHRASE
unset GITHUB_APP_ID GITHUB_APP_INSTALLATION_ID GITHUB_APP_PRIVATE_KEY_PEM
exec "$@"
