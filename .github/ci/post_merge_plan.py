#!/usr/bin/env python3
"""Classify a freshly saved plan and write its sanitized operator summary.

Usage: post_merge_plan.py MODE PRIVATE_DIR [ARTIFACT_DIR]

- `save`: the post-merge saved plan. Writes the provenance and applicable plan to ARTIFACT_DIR, and the policy
  output.
- `verify`: the read-only check after an apply. Fails when the fresh plan has any difference. Writes nothing.
- `drift`: report scheduled differences without saving evidence.
- `local`: a plan on an operator's machine (scripts/local-plan.sh). Writes nothing.
"""

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import sys

from deployment import DeploymentError, record
from plan_policy import profile_settings, rollout_policy
from stacks import load_stacks

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from plan_fingerprint import fingerprint, read_plan
from plan_rendering import PreviewError, render
from reviewed_plan import render_output_changes


def output(name, value):
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
        print(f"{name}={value}", file=stream)


@dataclass(frozen=True)
class Mode:
    title: str
    # The fresh plan must have no changes at all.
    require_no_changes: bool = False
    # Write the provenance and the applicable plan to the artifact directory, and the policy output.
    saves_artifact: bool = False


SAVE = Mode("saved plan", saves_artifact=True)
VERIFY = Mode("verify", require_no_changes=True)
LOCAL = Mode("local plan")
DRIFT = Mode("drift")
MODES = {"drift": DRIFT, "save": SAVE, "verify": VERIFY, "local": LOCAL}


def classify(private_directory, mode, artifact_directory=None):
    if mode.saves_artifact != (artifact_directory is not None):
        raise ValueError("Only a saved plan writes an artifact directory, and it needs one.")
    path = Path(private_directory, "plan.json")
    plan = read_plan(path)
    stack_id = os.environ["STACK_ID"]
    stack = load_stacks()[stack_id]
    profile = stack["credential_profile"]
    policy = rollout_policy(plan, profile)
    applicable = policy in {"routine", "delete", "repository-risk"}

    if mode is DRIFT:
        if plan.get("errored") or plan.get("complete") is False or plan.get("deferred_changes"):
            raise PreviewError("The scheduled plan is incomplete.")
        status = "Clean" if policy == "no-changes" and not plan.get("resource_drift") else "Changed"
        preview = render(path, profile=profile)
        print(f"### {status} — `{stack_id}`\n")
        print(preview)
        print(render_output_changes(plan))
        return

    print(f"### OpenTofu {mode.title} for `{stack_id}`\n")
    if applicable:
        print(render(path, "delete-plan" if policy in {"delete", "repository-risk"} else "plan", profile))
    elif policy in {"blocked", "no-changes"}:
        try:
            print(render(path, profile=profile))
        except PreviewError:
            pass

    if applicable and plan.get("output_changes"):
        print(render_output_changes(plan))

    if policy == "blocked":
        print(profile_settings(profile).block_reason or (
            "Apply is blocked. This plan contains unsupported operations, replacements, or state drift."
        ))
    elif policy == "no-changes":
        print("The fresh plan requires no apply.")
    elif policy == "repository-risk":
        print("This plan requires explicit repository-risk opt-in in the matching PR.")
    elif policy == "delete":
        print(profile_settings(profile).delete_notice)
    if mode.require_no_changes and policy != "no-changes":
        raise PreviewError("Fresh read-only verification found differences.")

    if not mode.saves_artifact:
        return

    # A zero-change or blocked plan still records that it observed newer state.
    digest = None
    if applicable or policy == "no-changes":
        try:
            digest = fingerprint(path, stack["state_identity"], os.environ["TF_VAR_shared_state_passphrase"], profile)
        except PreviewError:
            pass
    artifact = Path(artifact_directory)
    artifact.mkdir(mode=0o700)
    plan_file = Path(private_directory, "plan.tfplan")
    record(plan_file, artifact / "provenance.json", policy, digest)
    if applicable:
        shutil.copyfile(plan_file, artifact / "plan.tfplan")
        (artifact / "plan.tfplan").chmod(0o600)
    output("policy", policy)


if __name__ == "__main__":
    try:
        name, private, *artifact = sys.argv[1:]
        if len(artifact) > 1:
            raise ValueError("Usage: post_merge_plan.py MODE PRIVATE_DIR [ARTIFACT_DIR]")
        classify(private, MODES[name], *artifact)
    except (DeploymentError, PreviewError) as error:
        sys.exit(str(error))
    except (KeyError, TypeError, ValueError, OSError):
        sys.exit("The private OpenTofu plan could not be classified.")
