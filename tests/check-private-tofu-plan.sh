#!/usr/bin/env bash
# Run the same native OpenTofu operations used in CI, against disposable local state.
set -euo pipefail

cd "$(dirname "$0")/.."
expected_version=${1:-$(cat .opentofu-version)}
if [[ "$(tofu version -json | jq -r .terraform_version)" != "$expected_version" ]]; then
  echo "Use OpenTofu $expected_version for this check." >&2
  exit 1
fi
fixture=$(mktemp -d)
trap 'rm -rf "$fixture"' EXIT
mkdir "$fixture/config" "$fixture/private"

# Classify the saved plan from a copy of the CI code with one fixture stack,
# so the check never touches a registered stack's real state.
mkdir -p "$fixture/repository/.github" "$fixture/repository/stacks/fixture"
cp -R .github/ci "$fixture/repository/.github/ci"
cp -R scripts "$fixture/repository/scripts"
cp tests/fixtures/opentofu-client.json "$fixture/repository/opentofu-client.json"
unset OPENTOFU_CLIENT_CONFIG
export OPENTOFU_CLIENT_ROOT="$fixture/repository"
cat > "$fixture/repository/opentofu-stacks.json" <<'EOF'
{
  "fixture-zone": {
    "root": "stacks/fixture",
    "state_identity": "fixture-state",
    "credential_profile": "cloudflare-zone"
  }
}
EOF
export TF_VAR_shared_state_passphrase='fixture-only-encryption-passphrase'
cat > "$fixture/config/main.tf" <<'EOF'
terraform {
  encryption {
    key_provider "pbkdf2" "fixture" {
      passphrase = var.shared_state_passphrase
    }
    method "aes_gcm" "fixture" {
      keys = key_provider.pbkdf2.fixture
    }
    state {
      method   = method.aes_gcm.fixture
      enforced = true
    }
    plan {
      method   = method.aes_gcm.fixture
      enforced = true
    }
  }
}
variable "shared_state_passphrase" {
  type      = string
  sensitive = true
}
variable "verification" {
  type      = string
  sensitive = true
}
variable "ordinary" {
  type = string
}
resource "terraform_data" "verification" {
  input = var.verification
}
resource "terraform_data" "ordinary" {
  input = var.ordinary
}
EOF

printf 'verification = "fixture-secret-before"\nordinary = "fixture-public-before"\n' > "$fixture/config/terraform.tfvars"
tofu -chdir="$fixture/config" init -no-color > "$fixture/init.log" 2>&1
tofu -chdir="$fixture/config" apply -auto-approve -no-color > "$fixture/apply.log" 2>&1
printf 'verification = "fixture-secret-after"\nordinary = "fixture-public-after"\n' > "$fixture/config/terraform.tfvars"
scripts/run-private-tofu-plan.sh "$fixture/config" "$fixture/private" > "$fixture/wrapper.log" 2>&1 ||
  { echo "Native OpenTofu preview failed against disposable state." >&2; exit 1; }

python3 - "$fixture" "$expected_version" <<'PY'
import json
import os
from pathlib import Path
import subprocess
import sys

fixture = Path(sys.argv[1])
private = fixture / "private"
raw = (private / "plan.json").read_text()
binary = (private / "plan.tfplan").read_bytes()
action_log = (private / "tofu.log").read_text()
wrapper_log = (fixture / "wrapper.log").read_text()
secrets = ("fixture-secret-before", "fixture-secret-after")
ordinary = ("fixture-public-before", "fixture-public-after")
for value in secrets:
    assert value in raw, "Exercise actual cleartext JSON on both sides."
    assert value not in wrapper_log, "Sensitive value escaped the private OpenTofu log."
    assert value.encode() not in binary, "Sensitive value appears in the saved plan bytes."
for value in ordinary:
    assert value in action_log, "Exercise readable values in the private plan."

# Adapt terraform_data's shape to the Cloudflare fields using OpenTofu's actual sensitivity masks.
# The records are TXT records the zone stack owns, at the apex and at _dmarc.
plan = json.loads(raw)
assert plan["terraform_version"] == sys.argv[2]
names = {"ordinary": "example.com", "verification": "_dmarc.example.com"}
for resource in plan["resource_changes"]:
    resource.update(type="cloudflare_dns_record", address=resource["address"].replace("terraform_data.", "cloudflare_dns_record."))
    change = resource["change"]
    assert change["actions"] == ["update"], "The fixture must exercise in-place updates."
    for key in ("before", "after"):
        change[key] = {"name": names[resource["name"]], "type": "TXT", "content": change[key]["input"]}
    for key in ("before_sensitive", "after_sensitive", "after_unknown"):
        change[key] = {"content": change[key].get("input", False)}
(private / "dns.json").write_text(json.dumps(plan))
preview = subprocess.check_output([sys.executable, "scripts/plan_rendering.py", str(private / "dns.json")], text=True)
assert all(value in preview for value in ordinary)
assert all(value not in preview for value in secrets)
assert "_sensitive_" in preview

env = {
    **os.environ, "GITHUB_OUTPUT": str(fixture / "outputs"), "GITHUB_RUN_ID": "41", "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_REPOSITORY": "fixture/repo", "GITHUB_SHA": "a" * 40, "STACK_ID": "fixture-zone",
    "STATE_IDENTITY": "fixture-state",
}
(private / "plan.json").write_text(json.dumps(plan))
artifact = fixture / "saved"
runner = [sys.executable, str(fixture / "repository/.github/ci/post_merge_plan.py"), "save", str(private)]
summary = subprocess.check_output([*runner, str(artifact)], text=True, env=env)
metadata = json.loads((artifact / "provenance.json").read_text())
assert metadata["policy"] == "routine", "The real saved plan has routine OpenTofu changes."
assert (artifact / "plan.tfplan").read_bytes() == binary
assert all(value not in summary for value in secrets)
record = plan["resource_changes"][0]["change"]
after = record["after"]
for actions in (["delete"], ["delete", "create"], ["create", "delete"]):
    record.update(actions=actions, after=None if actions == ["delete"] else after)
    (private / "plan.json").write_text(json.dumps(plan))
    artifact = fixture / ("policy-" + "-".join(actions))
    summary = subprocess.check_output([*runner, str(artifact)], text=True, env=env)
    assert ("**Delete**" if actions == ["delete"] else "**Replace**") in summary
    assert "explicit confirmation" in summary
    assert json.loads((artifact / "provenance.json").read_text())["policy"] == "delete"
    assert (artifact / "plan.tfplan").read_bytes() == binary

# Exercise the same masked DNS changes through a minimal registration and a custom default.
# terraform_data also echoes its input into an unmarked output, so use the DNS projection above.
repository = fixture / "repository"
(repository / "opentofu-client.json").write_text(json.dumps({
    "stack_defaults": {"credential_profile": "example"},
    "credential_profiles": {"example": {
        "plan_environment": "example-plan", "apply_environment": "example-apply", "variables": {},
    }},
}))
(repository / "opentofu-stacks.json").write_text(json.dumps({
    "fixture-zone": {"root": "stacks/fixture", "state_identity": "fixture-state"},
}))
(private / "plan.json").write_bytes((private / "dns.json").read_bytes())
artifact = fixture / "generic"
summary = subprocess.check_output([*runner, str(artifact)], text=True, env=env)
assert json.loads((artifact / "provenance.json").read_text())["policy"] == "routine"
assert (artifact / "plan.tfplan").read_bytes() == binary
assert all(value not in summary for value in secrets)

PY

# The same encrypted plan must decrypt with its key and fail without it.
tofu -chdir="$fixture/config" show -json "$fixture/private/plan.tfplan" > "$fixture/decrypted.json" 2> "$fixture/show.log"
if TF_VAR_shared_state_passphrase='different-fixture-encryption-passphrase' \
  tofu -chdir="$fixture/config" show -json "$fixture/private/plan.tfplan" > /dev/null 2> "$fixture/wrong-key.log"; then
  echo "The encrypted fixture plan opened with the wrong key." >&2
  exit 1
fi

# Change configuration after planning. The apply must still use the saved configuration.
cp "$fixture/config/main.tf" "$fixture/reviewed.tf"
sed 's/input = var.ordinary/input = "unreviewed-replan-value"/' "$fixture/reviewed.tf" > "$fixture/config/main.tf"
mkdir "$fixture/apply" "$fixture/verify"
scripts/run-private-tofu-plan.sh "$fixture/config" "$fixture/apply" "$fixture/private/plan.tfplan" > "$fixture/apply-wrapper.log" 2>&1 ||
  { echo "Native OpenTofu apply failed against disposable state." >&2; exit 1; }
if grep -Eq 'fixture-secret|fixture-public|unreviewed-replan' "$fixture/apply-wrapper.log"; then
  echo "Private apply values escaped the wrapper." >&2
  exit 1
fi
cp "$fixture/reviewed.tf" "$fixture/config/main.tf"
scripts/run-private-tofu-plan.sh "$fixture/config" "$fixture/verify"
python3 - "$fixture/verify/plan.json" <<'PYTHON'
import json
from pathlib import Path
import sys

plan = json.loads(Path(sys.argv[1]).read_text())
assert not plan["errored"] and not plan.get("deferred_changes")
assert all(resource["change"]["actions"] == ["no-op"] for resource in plan.get("resource_changes", []))
PYTHON

# Remove one disposable record through a real encrypted delete plan.
sed '/^resource "terraform_data" "verification" {/,/^}/d' "$fixture/reviewed.tf" > "$fixture/config/main.tf"
mkdir "$fixture/delete" "$fixture/apply-delete" "$fixture/verify-delete"
scripts/run-private-tofu-plan.sh "$fixture/config" "$fixture/delete"
jq -e '[.resource_changes[] | select(.change.actions != ["no-op"])] |
  length == 1 and .[0].address == "terraform_data.verification" and .[0].change.actions == ["delete"]' \
  "$fixture/delete/plan.json" > /dev/null
scripts/run-private-tofu-plan.sh "$fixture/config" "$fixture/apply-delete" "$fixture/delete/plan.tfplan"
scripts/run-private-tofu-plan.sh "$fixture/config" "$fixture/verify-delete"
jq -e '.errored == false and all(.resource_changes[]; .change.actions == ["no-op"])' \
  "$fixture/verify-delete/plan.json" > /dev/null

echo "Native OpenTofu exact encrypted update and delete applies passed fresh zero-change verification."
