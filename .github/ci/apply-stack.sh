#!/usr/bin/env bash
set -euo pipefail

# The platform checkout holding this script. The working directory is the client repository.
platform=$(cd "$(dirname "$0")/../.." && pwd -P)

trap 'rm -rf "$APPLY_DIR"' EXIT
unset GH_TOKEN
"$platform/scripts/run-private-tofu-plan.sh" "$STACK_ROOT" "$APPLY_DIR" "$APPLY_DIR/plan.tfplan"
printf 'Applied reviewed run %s, artifact %s, for commit `%s`.\n' \
  "$PLAN_RUN_ID" "$PLAN_ARTIFACT_ID" "$GITHUB_SHA" >> "$GITHUB_STEP_SUMMARY"
