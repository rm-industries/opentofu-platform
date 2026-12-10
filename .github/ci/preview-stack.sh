#!/usr/bin/env bash
set -euo pipefail

# The platform checkout holding this script. The working directory holds the trusted
# client checkout and the proposed test merge.
platform=$(cd "$(dirname "$0")/../.." && pwd -P)

private_dir=$(mktemp -d)
trap 'rm -rf "$private_dir"' EXIT
stack="proposed/$STACK_ROOT"
test "$(realpath "$stack")" = "$PWD/$stack"
"$platform/scripts/run-private-tofu-plan.sh" "$stack" "$private_dir"
python3 "$platform/.github/ci/preview.py" render "$private_dir/plan.json" proposed > "$RUNNER_TEMP/preview.json"
