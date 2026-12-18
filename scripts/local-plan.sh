#!/usr/bin/env bash
# Plan one stack of a client checkout on this machine, with the credentials CI's plan job uses, and print only the
# sanitized result.
#
# Usage: OPENTOFU_CLIENT_ROOT=/path/to/client scripts/local-plan.sh STACK_ID [OP_ENVIRONMENT_ID]
#
# The plan 1Password Environment's ID comes from the second argument or OP_ENVIRONMENT_ID. Credentials load the
# way CI loads them: `op run --environment` starts the platform's credential loader, which runs the private plan,
# and only the sanitized rendering is printed. Nothing is read from an env file or sourced as shell.
#
# The plan GitHub environment's non-secret variables (state endpoint and region, TF_VAR_cloudflare_account_id,
# TF_VAR_cloudflare_zone_id and ORGANIZATION_BILLING_EMAIL) come from this shell when exported, and otherwise from
# the selected profile's plan GitHub environment through `gh`. The repository is OPENTOFU_CLIENT_REPOSITORY
# (owner/name) or the one `gh repo view` finds in the client checkout.
#
# 1Password must answer within LOCAL_PLAN_OP_TIMEOUT seconds (default 45). A locked app or a missing sign-in
# stops the run with a clear message instead of waiting forever. A stopped `op` gets SIGTERM, then SIGKILL after
# LOCAL_PLAN_KILL_GRACE seconds (default 5).
set -euo pipefail

platform=$(cd "$(dirname "$0")/.." && pwd -P)
script="$platform/scripts/local-plan.sh"
# Inner stages run in a bash that the 1Password Environment's values can't script or trace.
clean_bash=(env -u BASH_ENV -u SHELLOPTS bash)

fail() {
  echo "$1" >&2
  exit 1
}

# Stages that run inside `op run`. They are not part of the command's interface: each refuses to run unless the
# outer stage's marker, a random value in its private directory, matches LOCAL_PLAN_STAGE. Every value that decides
# what runs comes from the arguments, never from the environment `op run` loads.
# Arguments: PRIVATE_DIR CLIENT STACK_ID STACK_ROOT CREDENTIAL_PROFILE CREDENTIAL_STAGE
internal_stage() {
  set +x
  local marker=
  [[ -n "${1:-}" && -f "$1/stage" ]] && marker=$(< "$1/stage")
  [[ -n "$marker" && "${LOCAL_PLAN_STAGE:-}" == "$marker" ]] ||
    fail 'This is an internal stage of local-plan.sh. Run: local-plan.sh STACK_ID [OP_ENVIRONMENT_ID]'
  (( $# == 6 )) || fail 'The internal stage of local-plan.sh got the wrong arguments.'
  private_dir=$1
  cd "$2"
  export OPENTOFU_CLIENT_ROOT="$2" STACK_ID="$3" STACK_ROOT="$4" CREDENTIAL_PROFILE="$5"
  export CREDENTIAL_SOURCE=onepassword-service-account
}

case "${1:-}" in
  --loaded)
    shift
    internal_stage "$@"
    # 1Password answered and loaded the Environment. The watchdog stops timing here.
    : > "$private_dir/ready"
    stage=$6
    exec "${clean_bash[@]}" "$platform/.github/ci/with-stack-credentials.sh" "$stage" read \
      "${clean_bash[@]}" "$script" --plan "$@"
    ;;
  --plan)
    shift
    internal_stage "$@"
    "$platform/scripts/run-private-tofu-plan.sh" "$STACK_ROOT" "$private_dir"
    exec python3 "$platform/.github/ci/post_merge_plan.py" local "$private_dir"
    ;;
esac

(( $# >= 1 && $# <= 2 )) || fail 'Usage: OPENTOFU_CLIENT_ROOT=/path/to/client scripts/local-plan.sh STACK_ID [OP_ENVIRONMENT_ID]'
stack_id=$1
environment_id=${2:-${OP_ENVIRONMENT_ID:-}}
[[ -n "$environment_id" ]] ||
  fail "Missing the plan 1Password Environment ID. Pass it as the second argument or set OP_ENVIRONMENT_ID."
timeout=${LOCAL_PLAN_OP_TIMEOUT:-45}
[[ "$timeout" =~ ^[1-9][0-9]*$ ]] || fail 'LOCAL_PLAN_OP_TIMEOUT must be a whole number of seconds.'
grace=${LOCAL_PLAN_KILL_GRACE:-5}
[[ "$grace" =~ ^[1-9][0-9]*$ ]] || fail 'LOCAL_PLAN_KILL_GRACE must be a whole number of seconds.'
client=$(cd "${OPENTOFU_CLIENT_ROOT:-.}" && pwd -P) || fail 'OPENTOFU_CLIENT_ROOT is not a directory.'
export OPENTOFU_CLIENT_ROOT="$client"

umask 077
private_dir=$(mktemp -d)
pid=

# Stop `op` and everything it started: SIGTERM, then SIGKILL once the grace period ends. `op` leads its own
# process group, so the stages and OpenTofu under it stop too.
stop() {
  [[ -n "$pid" ]] || return 0
  kill -TERM -- "-$pid" 2> /dev/null || kill -TERM "$pid" 2> /dev/null || true
  local deadline=$((SECONDS + grace))
  while kill -0 -- "-$pid" 2> /dev/null && (( SECONDS < deadline )); do
    sleep 0.1
  done
  kill -KILL -- "-$pid" 2> /dev/null || kill -KILL "$pid" 2> /dev/null || true
  wait "$pid" 2> /dev/null || true
  pid=
}
cleanup() {
  stop
  rm -rf "$private_dir"
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

# The stack's root and credential profile, from the client's registry and the platform's profiles.
if ! GITHUB_OUTPUT="$private_dir/stack" python3 "$platform/.github/ci/stacks.py" "$stack_id" > /dev/null; then
  exit 1
fi
stack_root=$(sed -n 's/^root=//p' "$private_dir/stack")
credential_profile=$(sed -n 's/^credential_profile=//p' "$private_dir/stack")

# The plan GitHub environment's non-secret variables, as NAME_HERE:NAME_ON_GITHUB.
plan_environment=$(sed -n 's/^plan_environment=//p' "$private_dir/stack")
plan_variables=()
read -r -a profile_inputs <<< "$(sed -n 's/^profile_inputs=//p' "$private_dir/stack")"
for name in "${profile_inputs[@]}"; do
  variable=${name#TF_VAR_}
  plan_variables+=("$name:${variable^^}")
done
case "$credential_profile" in
  website-hosting) plan_variables+=(TF_VAR_cloudflare_account_id:CLOUDFLARE_ACCOUNT_ID TF_VAR_cloudflare_zone_id:CLOUDFLARE_ZONE_ID) ;;
  cloudflare-zone) plan_variables+=(TF_VAR_cloudflare_zone_id:CLOUDFLARE_ZONE_ID) ;;
  github-repositories)
    if [[ "$stack_id" == github-organization ]]; then
      plan_variables+=(ORGANIZATION_BILLING_EMAIL:ORGANIZATION_BILLING_EMAIL)
    fi
    ;;
esac
if [[ -z "${R2_STATE_ENDPOINT:-}" && -z "${B2_STATE_ENDPOINT:-}" ]]; then
  plan_variables+=(R2_STATE_ENDPOINT:R2_STATE_ENDPOINT B2_STATE_ENDPOINT:B2_STATE_ENDPOINT)
fi
if [[ -z "${R2_STATE_ENDPOINT:-}" ]]; then
  plan_variables+=(B2_STATE_REGION:B2_STATE_REGION)
fi
missing=()
for pair in "${plan_variables[@]}"; do
  name=${pair%%:*}
  [[ -n "${!name+set}" ]] || missing+=("$pair")
done
if (( ${#missing[@]} )); then
  names=$(printf '%s, ' "${missing[@]%%:*}")
  unavailable="Could not read the $plan_environment GitHub environment's variables for the client repository with gh, so ${names%, } are not set. Export them, or run gh auth login and check that the client repository (OPENTOFU_CLIENT_REPOSITORY, or the checkout's GitHub remote) has a $plan_environment environment."
  repository=${OPENTOFU_CLIENT_REPOSITORY:-}
  if [[ -z "$repository" ]]; then
    repository=$(cd "$client" && gh repo view --json nameWithOwner --jq .nameWithOwner 2> /dev/null) ||
      fail "$unavailable"
  fi
  [[ "$repository" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || fail "$unavailable"
  gh api "repos/$repository/environments/$plan_environment/variables?per_page=30" --paginate --slurp \
    > "$private_dir/variables.json" 2> /dev/null || fail "$unavailable"
  for pair in "${missing[@]}"; do
    value=$(python3 -c '
import json, sys
pages = json.load(open(sys.argv[1]))
values = [variable["value"] for page in pages for variable in page["variables"] if variable["name"] == sys.argv[2]]
print(values[0] if values else "")
' "$private_dir/variables.json" "${pair#*:}") || fail "$unavailable"
    # A variable the environment lacks stays unset, and the credential loader names it if the stack needs it.
    [[ -z "$value" ]] || export "${pair%%:*}=$value"
  done
fi

for name in "${profile_inputs[@]}"; do
  [[ -n "${!name:-}" ]] || fail "Missing required profile input: $name"
done

# Local planning always uses the operator's 1Password session.
export R2_STATE_REGION="${R2_STATE_REGION:-auto}"
# CI's loader receives only the loaded Environment's values.
unset OP_SERVICE_ACCOUNT_TOKEN B2_STATE_ACCESS_KEY_ID B2_STATE_SECRET_ACCESS_KEY \
  R2_STATE_ACCESS_KEY_ID R2_STATE_SECRET_ACCESS_KEY TOFU_STATE_PASSPHRASE \
  CLOUDFLARE_API_TOKEN GITHUB_APP_ID GITHUB_APP_INSTALLATION_ID GITHUB_APP_PRIVATE_KEY_PEM

# The marker that lets the internal stages run.
LOCAL_PLAN_STAGE=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
printf '%s' "$LOCAL_PLAN_STAGE" > "$private_dir/stage"
export LOCAL_PLAN_STAGE

locked="1Password is locked or not signed in, or cannot open Environment $environment_id. Unlock the 1Password app (or run op signin), check the Environment ID, and try again."

cd "$client"
# Job control gives `op` its own process group, so stop() reaches everything it starts.
set -m
STATE_IDENTITY="$(sed -n 's/^state_identity=//p' "$private_dir/stack")" STACK_ROOT="$stack_root" \
python3 -I "$platform/.github/ci/provider_credentials.py" local "$credential_profile" "$stack_id" "$environment_id" "$private_dir/ready" \
  "${clean_bash[@]}" "$script" --loaded \
  "$private_dir" "$client" "$stack_id" "$stack_root" "$credential_profile" &
pid=$!
set +m
deadline=$((SECONDS + timeout))
while [[ ! -e "$private_dir/ready" ]] && kill -0 "$pid" 2> /dev/null; do
  if (( SECONDS >= deadline )); then
    stop
    fail "$locked"
  fi
  sleep 0.2
done
status=0
wait "$pid" || status=$?
pid=
[[ -e "$private_dir/ready" ]] || fail "$locked"
exit "$status"
