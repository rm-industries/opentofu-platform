#!/usr/bin/env bash
set -euo pipefail

bash scripts/import-reviewed-resources.sh "$STACK_DIR" "$OPERATION" >> "$GITHUB_STEP_SUMMARY"
printf '\nCommit `%s` · Run %s\n' "$GITHUB_SHA" "$GITHUB_RUN_ID" >> "$GITHUB_STEP_SUMMARY"
