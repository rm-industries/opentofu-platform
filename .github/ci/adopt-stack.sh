#!/usr/bin/env bash
set -euo pipefail

# The platform checkout holding this script. The working directory is the client repository.
platform=$(cd "$(dirname "$0")/../.." && pwd -P)

bash "$platform/scripts/import-reviewed-resources.sh" "$STACK_DIR" "$OPERATION" >> "$GITHUB_STEP_SUMMARY"
printf '\nCommit `%s` · Run %s\n' "$GITHUB_SHA" "$GITHUB_RUN_ID" >> "$GITHUB_STEP_SUMMARY"
