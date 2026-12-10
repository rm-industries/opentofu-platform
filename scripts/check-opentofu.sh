#!/usr/bin/env bash
set -euo pipefail

tofu fmt -check -recursive

# Every tracked OpenTofu root: the shared modules here, and the stacks in a client repository.
git ls-files -z -- 'modules/*.tf' 'modules/*.tofu' 'stacks/*.tf' 'stacks/*.tf.json' 'stacks/*.tofu' 'stacks/*.tofu.json' |
  while IFS= read -r -d '' file; do
    printf '%s\0' "${file%/*}"
  done |
  sort -zu |
  while IFS= read -r -d '' root; do
    printf 'Validating %s\n' "$root"
    case "$root" in
      # A module has no lock file: its callers pin the providers.
      modules/*)
        tofu -chdir="$root" init -backend=false -input=false -no-color
        tofu -chdir="$root" validate -no-color
        tofu -chdir="$root" test -no-color
        ;;
      *)
        tofu -chdir="$root" init -backend=false -input=false -lockfile=readonly -no-color
        tofu -chdir="$root" validate -no-color
        ;;
    esac
  done
