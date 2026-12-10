#!/usr/bin/env bash
# Plan one stack of a client checkout on this machine, with the credentials CI's plan job uses, and print only the
# sanitized result.
#
# Usage: OPENTOFU_CLIENT_ROOT=/path/to/client scripts/local-plan.sh STACK_ID [OP_ENVIRONMENT_ID]
#
# The plan 1Password Environment's ID comes from the second argument or OP_ENVIRONMENT_ID. Credentials load the
# way CI loads them: `op run --environment` starts the platform's credential loader, which runs the private plan,
# and only the sanitized rendering is printed. Nothing is read from an env file or sourced as shell. Export the
# plan GitHub environment's non-secret variables first: R2_STATE_ENDPOINT, TF_VAR_cloudflare_account_id,
# TF_VAR_cloudflare_zone_id and, for the organization stack, ORGANIZATION_BILLING_EMAIL.
#
# 1Password must answer within LOCAL_PLAN_OP_TIMEOUT seconds (default 45). A locked app or a missing sign-in
# stops the run with a clear message instead of waiting forever.
set -euo pipefail

platform=$(cd "$(dirname "$0")/.." && pwd -P)
script="$platform/scripts/local-plan.sh"

fail() {
  echo "$1" >&2
  exit 1
}

# Stages that run inside `op run`. They are not part of the command's interface.
case "${1:-}" in
  --loaded)
    # 1Password answered and loaded the Environment. The watchdog stops timing here.
    : > "$LOCAL_PLAN_READY"
    shift
    exec bash "$platform/.github/ci/with-stack-credentials.sh" loaded read bash "$script" --plan "$@"
    ;;
  --plan)
    private_dir=$2
    "$platform/scripts/run-private-tofu-plan.sh" "$STACK_ROOT" "$private_dir"
    exec python3 "$platform/.github/ci/post_merge_plan.py" "$private_dir" "$private_dir/unused" 'local plan'
    ;;
esac

(( $# >= 1 && $# <= 2 )) || fail 'Usage: OPENTOFU_CLIENT_ROOT=/path/to/client scripts/local-plan.sh STACK_ID [OP_ENVIRONMENT_ID]'
stack_id=$1
environment_id=${2:-${OP_ENVIRONMENT_ID:-}}
[[ -n "$environment_id" ]] ||
  fail "Missing the plan 1Password Environment ID. Pass it as the second argument or set OP_ENVIRONMENT_ID."
timeout=${LOCAL_PLAN_OP_TIMEOUT:-45}
[[ "$timeout" =~ ^[1-9][0-9]*$ ]] || fail 'LOCAL_PLAN_OP_TIMEOUT must be a whole number of seconds.'
client=$(cd "${OPENTOFU_CLIENT_ROOT:-.}" && pwd -P) || fail 'OPENTOFU_CLIENT_ROOT is not a directory.'
export OPENTOFU_CLIENT_ROOT="$client"

private_dir=$(mktemp -d)
pid=
cleanup() {
  [[ -z "$pid" ]] || kill "$pid" 2> /dev/null || true
  rm -rf "$private_dir"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# The stack's root and credential profile, from the client's registry and the platform's profiles.
if ! GITHUB_OUTPUT="$private_dir/stack" python3 "$platform/.github/ci/stacks.py" "$stack_id" > /dev/null; then
  exit 1
fi
STACK_ROOT=$(sed -n 's/^root=//p' "$private_dir/stack")
CREDENTIAL_PROFILE=$(sed -n 's/^credential_profile=//p' "$private_dir/stack")
export STACK_ID="$stack_id" STACK_ROOT CREDENTIAL_PROFILE
# The loader accepts only a 1Password source. A local run is one: op run loads the same Environment CI reads.
export CREDENTIAL_SOURCE=onepassword-service-account R2_STATE_REGION="${R2_STATE_REGION:-auto}"
export LOCAL_PLAN_READY="$private_dir/ready"
# CI's loader receives only the loaded Environment's values.
unset OP_SERVICE_ACCOUNT_TOKEN R2_STATE_ACCESS_KEY_ID R2_STATE_SECRET_ACCESS_KEY TOFU_STATE_PASSPHRASE \
  CLOUDFLARE_API_TOKEN GITHUB_APP_ID GITHUB_APP_INSTALLATION_ID GITHUB_APP_PRIVATE_KEY_PEM

locked="1Password is locked or not signed in, or cannot open Environment $environment_id. Unlock the 1Password app (or run op signin), check the Environment ID, and try again."

cd "$client"
op run --environment "$environment_id" -- bash "$script" --loaded "$private_dir" &
pid=$!
deadline=$((SECONDS + timeout))
while [[ ! -e "$LOCAL_PLAN_READY" ]] && kill -0 "$pid" 2> /dev/null; do
  if (( SECONDS >= deadline )); then
    kill "$pid" 2> /dev/null || true
    wait "$pid" 2> /dev/null || true
    pid=
    fail "$locked"
  fi
  sleep 0.2
done
status=0
wait "$pid" || status=$?
pid=
[[ -e "$LOCAL_PLAN_READY" ]] || fail "$locked"
exit "$status"
