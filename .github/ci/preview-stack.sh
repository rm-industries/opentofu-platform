#!/usr/bin/env bash
set -euo pipefail

private_dir=$(mktemp -d)
trap 'rm -rf "$private_dir"' EXIT
stack="proposed/$STACK_ROOT"
test "$(realpath "$stack")" = "$PWD/$stack"
trusted/scripts/run-private-tofu-plan.sh "$stack" "$private_dir"
python3 trusted/.github/ci/preview.py render "$private_dir/plan.json" proposed > "$RUNNER_TEMP/preview.json"
