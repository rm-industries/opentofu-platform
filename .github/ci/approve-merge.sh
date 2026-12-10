#!/usr/bin/env bash
# Decide whether a merged plan may apply automatically. The decision and its reason go to the job log and the
# step summary. Usage: approve-merge.sh PROVENANCE_JSON
set -euo pipefail

# The platform checkout holding this script. The working directory is the client repository.
platform=$(cd "$(dirname "$0")/../.." && pwd -P)

python3 "$platform/.github/ci/merge_approval.py" "$1" | tee -a "$GITHUB_STEP_SUMMARY"
