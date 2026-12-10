#!/usr/bin/env bash
# Decide whether a merged plan may apply automatically. The decision and its reason go to the job log and the
# step summary. Usage: approve-merge.sh PROVENANCE_JSON
set -euo pipefail

python3 .github/ci/merge_approval.py "$1" | tee -a "$GITHUB_STEP_SUMMARY"
