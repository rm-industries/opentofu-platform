#!/usr/bin/env bash
# Import the reviewed address and ID pairs in a stack's imports.txt, then require a zero-change plan.
# Usage: import-reviewed-resources.sh <stack-root> plan|import
set -euo pipefail
umask 077
export TF_IN_AUTOMATION=true
stack_dir=$1
operation=$2
case "$operation" in
  plan | import) ;;
  *) echo "Expected the adoption operation plan or import." >&2; exit 1 ;;
esac
manifest="$stack_dir/imports.txt"
if [[ ! -f "$manifest" ]]; then
  echo "The stack has no imports.txt manifest." >&2
  exit 1
fi

log=$(mktemp)
trap 'rm -f "$log"' EXIT
tofu_cmd=(tofu "-chdir=$stack_dir")
run_quietly() {
  if ! "${tofu_cmd[@]}" "$@" > "$log" 2>&1; then
    echo "OpenTofu $1 failed. Inspect configuration and credentials privately." >&2
    return 1
  fi
}

# Each line holds one managed resource address and its provider import ID. Blank lines and # comments are ignored.
address_pattern='^(module\.[a-z_][a-z0-9_-]*(\[[0-9]+\]|\["[^"[:space:]]+"\])?\.)*[a-z][a-z0-9_]*\.[a-z_][a-z0-9_-]*(\[[0-9]+\]|\["[^"[:space:]]+"\])?$'
addresses=()
ids=()
declare -A seen_addresses=() seen_ids=()
while read -r address import_id extra || [[ -n "$address$import_id$extra" ]]; do
  if [[ -z "$address" || "$address" == \#* ]]; then
    continue
  fi
  if [[ ! "$address" =~ $address_pattern || "$address" == data.* || -z "$import_id" || -n "$extra" ]]; then
    echo "Invalid import manifest entry." >&2
    exit 1
  fi
  # An import ID names one object of one resource type, so it may repeat across types.
  [[ "$address" =~ (^|\.)([a-z][a-z0-9_]*)\.[a-z_][a-z0-9_-]*(\[[^]]*\])?$ ]]
  typed_id="${BASH_REMATCH[2]} $import_id"
  if [[ -v 'seen_addresses[$address]' || -v 'seen_ids[$typed_id]' ]]; then
    echo "Duplicate address or import ID in the import manifest." >&2
    exit 1
  fi
  seen_addresses[$address]=1
  seen_ids[$typed_id]=1
  addresses+=("$address")
  ids+=("$import_id")
done < "$manifest"
if (( ${#addresses[@]} == 0 )); then
  echo "The import manifest is empty." >&2
  exit 1
fi

# Each managed resource in state, as "address<TAB>id" lines. One read covers every address.
# GitHub Pages imports by repository name but stores the numeric repository ID, so it is
# read by its repository name instead.
read_state() {
  local state
  if ! state=$("${tofu_cmd[@]}" show -json -no-color 2> "$log" |
    jq -r '.values.root_module // {} | recurse(.child_modules[]?) | .resources[]? | select(.mode == "managed")
      | "\(.address)\t\(if .type == "github_repository_pages" then .values.repository else .values.id end // "")"'); then
    echo "OpenTofu could not inspect state." >&2
    exit 1
  fi
  declare -gA state_ids=()
  local address id
  while IFS=$'\t' read -r address id; do
    if [[ -n "$address" ]]; then state_ids[$address]=$id; fi
  done <<< "$state"
}

# bound ADDRESS IMPORT_ID: the address is tracked and holds the reviewed object. A provider
# whose import ID is composite (zone/record, repository:branch) stores its last part as the ID.
bound() {
  local id=${state_ids[$1]}
  [[ -n "$id" && ( "$id" == "$2" || "$2" == */"$id" || "$2" == *:"$id" ) ]]
}

# check_tracked ADDRESS IMPORT_ID fails when the address holds a different object.
check_tracked() {
  if [[ -v 'state_ids[$1]' ]] && ! bound "$1" "$2"; then
    echo "The address holds a different object than its reviewed import ID: $1." >&2
    exit 1
  fi
}

run_quietly init -input=false -lockfile=readonly -no-color
read_state
imported=false
for index in "${!addresses[@]}"; do
  address=${addresses[index]}
  check_tracked "$address" "${ids[index]}"
  if [[ ! -v 'state_ids[$address]' && "$operation" == import ]]; then
    run_quietly import -input=false -no-color "$address" "${ids[index]}"
    imported=true
  fi
done
if [[ "$imported" == true ]]; then
  read_state
fi
for index in "${!addresses[@]}"; do
  address=${addresses[index]}
  if [[ ! -v 'state_ids[$address]' ]]; then
    echo "The reviewed resource is missing from state: $address." >&2
    exit 1
  fi
  check_tracked "$address" "${ids[index]}"
done

status=0
"${tofu_cmd[@]}" plan -input=false -no-color -detailed-exitcode > "$log" 2>&1 || status=$?
case "$status" in
  0) printf 'OpenTofu verified %s reviewed resources in state and zero changes.\n' "${#addresses[@]}" ;;
  2) echo "The adopted stack has a non-empty plan." >&2; exit 1 ;;
  *) echo "OpenTofu could not verify the adopted stack." >&2; exit 1 ;;
esac
