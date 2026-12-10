#!/usr/bin/env bash
set -euo pipefail

private_dir=$(mktemp -d)
trap 'rm -rf "$private_dir"' EXIT
scripts/run-private-tofu-plan.sh "$STACK_ROOT" "$private_dir"
python3 .github/ci/post_merge_plan.py "$private_dir" "$RUNNER_TEMP/stack-plan" 'saved plan' | tee -a "$GITHUB_STEP_SUMMARY"
