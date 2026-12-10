#!/usr/bin/env bash
# Plan privately or apply an explicit encrypted OpenTofu saved plan.
set -euo pipefail
umask 077
export TF_IN_AUTOMATION=true

config=$(cd "$1" && pwd -P)
private_dir=$(cd "$2" && pwd -P)
log="$private_dir/tofu.log"
tofu_cmd=(tofu "-chdir=$config")

run_quietly() {
  if ! "${tofu_cmd[@]}" "$@" >> "$log" 2>&1; then
    echo "OpenTofu $1 failed. Inspect configuration, credentials, and state privately." >&2
    return 1
  fi
}

check_encrypted() {
  if ! jq -e '.encryption_version == "v0" and (.encrypted_data | type == "string" and length > 0)'     "$1" > /dev/null 2>&1; then
    echo "Expected an encrypted OpenTofu saved plan." >&2
    return 1
  fi
}

if (( $# == 3 )); then
  saved_plan=$(realpath "$3")
  check_encrypted "$saved_plan"
  run_quietly init -input=false -lockfile=readonly -no-color
  run_quietly apply -input=false -no-color "$saved_plan"
  exit
fi

run_quietly init -input=false -lockfile=readonly -no-color
if ! "${tofu_cmd[@]}" providers schema -json > "$private_dir/provider-schema.json" 2>> "$log"; then
  echo "OpenTofu could not read the provider schema." >&2
  exit 1
fi
run_quietly plan -input=false -no-color "-out=$private_dir/plan.tfplan"
check_encrypted "$private_dir/plan.tfplan"
if ! "${tofu_cmd[@]}" show -json "$private_dir/plan.tfplan" > "$private_dir/plan.json" 2>> "$log"; then
  echo "OpenTofu could not read the saved plan. Inspect it privately." >&2
  exit 1
fi
