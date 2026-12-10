#!/usr/bin/env bash
set -euo pipefail

tofu fmt -check -recursive

git ls-files -z -- 'stacks/*.tf' 'stacks/*.tf.json' 'stacks/*.tofu' 'stacks/*.tofu.json' |
  while IFS= read -r -d '' file; do
    printf '%s\0' "${file%/*}"
  done |
  sort -zu |
  while IFS= read -r -d '' stack; do
    printf 'Validating %s\n' "$stack"
    tofu -chdir="$stack" init -backend=false -input=false -lockfile=readonly -no-color
    tofu -chdir="$stack" validate -no-color
  done
