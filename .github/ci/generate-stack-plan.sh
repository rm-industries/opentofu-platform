#!/usr/bin/env bash
set -euo pipefail

# The platform checkout holding this script. The working directory is the client repository.
platform=$(cd "$(dirname "$0")/../.." && pwd -P)

private_dir=$(mktemp -d)
trap 'rm -rf "$private_dir"' EXIT
"$platform/scripts/run-private-tofu-plan.sh" "$STACK_ROOT" "$private_dir"
python3 "$platform/.github/ci/post_merge_plan.py" "$private_dir" "$RUNNER_TEMP/stack-plan" 'saved plan' | tee -a "$GITHUB_STEP_SUMMARY"
