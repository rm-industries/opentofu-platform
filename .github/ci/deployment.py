#!/usr/bin/env python3
"""Bind an encrypted OpenTofu plan to the trusted workflow run and artifact."""

from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import zipfile
from urllib.parse import quote


WORKFLOW = ".github/workflows/opentofu-plan.yml"


class DeploymentError(Exception):
    pass


def api(endpoint, *args):
    return json.loads(download(endpoint, *args))


def download(endpoint, *args):
    return subprocess.run(["gh", "api", endpoint, *args], check=True, capture_output=True).stdout


def paginated(endpoint, key=None):
    """Every item of a paginated list endpoint, flattened across pages. `key` names the list inside each page when
    the endpoint wraps it in an object, as the Actions endpoints do."""
    return [item for page in api(endpoint, "--paginate", "--slurp") for item in (page[key] if key else page)]


def current_main():
    repo, sha = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"]
    if (
        os.environ["GITHUB_REF"] != "refs/heads/main"
        or os.environ["GITHUB_EVENT_NAME"] not in {"push", "workflow_dispatch"}
        or api(f"repos/{repo}/branches/main")["commit"]["sha"] != sha
    ):
        raise DeploymentError("Use a fresh OpenTofu plan for the current main commit.")


def identity(run_id, attempt):
    return {
        "repository": os.environ["GITHUB_REPOSITORY"],
        "stack": os.environ["STACK_ID"],
        "state_identity": os.environ["STATE_IDENTITY"],
        "workflow": WORKFLOW,
        "sha": os.environ["GITHUB_SHA"],
        "run_id": run_id,
        "run_attempt": attempt,
    }


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def check_encryption(plan):
    container = json.loads(plan)
    if (
        container["encryption_version"] != "v0"
        or not isinstance(container["encrypted_data"], str)
        or not container["encrypted_data"]
    ):
        raise DeploymentError("Expected an encrypted OpenTofu saved plan.")


def record(plan_file, destination, policy, fingerprint):
    plan = Path(plan_file).read_bytes()
    check_encryption(plan)
    metadata = identity(int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"]))
    metadata.update(
        created_at=datetime.now(timezone.utc).isoformat(), plan_sha256=sha256(plan),
        policy=policy, fingerprint=fingerprint,
    )
    Path(destination).write_text(json.dumps(metadata) + "\n")


def fresh(timestamp, now):
    return timedelta(0) <= now - datetime.fromisoformat(timestamp.replace("Z", "+00:00")) < timedelta(hours=1)


def authorize_dispatch():
    repo = os.environ["GITHUB_REPOSITORY"]
    requester = os.environ["GITHUB_ACTOR"]
    for actor in {requester, os.environ["GITHUB_TRIGGERING_ACTOR"]}:
        access = api(f"repos/{repo}/collaborators/{quote(actor, safe='')}/permission")
        if (
            access["user"]["type"] != "User" or access["permission"] not in {"admin", "maintain", "write"}
            or (actor == requester and str(access["user"]["id"]) != os.environ["GITHUB_ACTOR_ID"])
        ):
            raise DeploymentError("Both the original operator and rerun operator need repository write access.")


def validate_artifact(now):
    current_main()
    repo = os.environ["GITHUB_REPOSITORY"]
    repo_id = int(os.environ["GITHUB_REPOSITORY_ID"])
    sha = os.environ["GITHUB_SHA"]
    run_id, artifact_id = (os.environ[key] for key in ("PLAN_RUN_ID", "PLAN_ARTIFACT_ID"))
    if any(not re.fullmatch(r"[1-9][0-9]*", value) for value in (run_id, artifact_id)):
        raise DeploymentError("Enter the reviewed plan run ID and artifact ID.")
    root = f"repos/{repo}/actions"
    automatic = os.environ["GITHUB_EVENT_NAME"] == "push"
    if automatic and int(run_id) != int(os.environ["GITHUB_RUN_ID"]):
        raise DeploymentError("Automatic apply requires a plan from its own post-merge run.")
    if not automatic:
        authorize_dispatch()
    workflow = api(f"{root}/workflows/{Path(WORKFLOW).name}")
    run = api(f"{root}/runs/{run_id}")
    artifact = api(f"{root}/artifacts/{artifact_id}")
    expected = identity(int(run_id), run["run_attempt"])
    expected_run = {
        "id": int(run_id), "workflow_id": workflow["id"], "path": WORKFLOW,
        "head_branch": "main", "head_sha": sha,
    }
    expected_artifact_run = {
        "id": int(run_id), "head_sha": sha, "head_branch": "main",
        "repository_id": repo_id, "head_repository_id": repo_id,
    }
    if (
        workflow["path"] != WORKFLOW
        or any(run.get(key) != value for key, value in expected_run.items())
        or run["event"] not in {"push", "workflow_dispatch"}
        or (automatic and (
            run["event"] != "push" or run["run_attempt"] != int(os.environ["GITHUB_RUN_ATTEMPT"])
        ))
        or run["repository"]["full_name"] != repo
        or run["head_repository"]["full_name"] != repo
        or artifact["id"] != int(artifact_id)
        or artifact["name"] != f"{os.environ['STACK_ID']}-plan-{run['run_attempt']}"
        or artifact["expired"] is not False
        or any(artifact["workflow_run"].get(key) != value for key, value in expected_artifact_run.items())
    ):
        raise DeploymentError("The artifact does not belong to the selected successful main OpenTofu plan run and attempt.")

    jobs = paginated(f"{root}/runs/{run_id}/attempts/{run['run_attempt']}/jobs?per_page=100", "jobs")
    job_name = f"Plan {os.environ['STACK_ID']}"
    plan_jobs = [
        job for job in jobs if job["name"] == job_name or job["name"].endswith(f" / {job_name}")
    ]
    if len(plan_jobs) != 1 or plan_jobs[0]["status"] != "completed" or plan_jobs[0]["conclusion"] != "success":
        raise DeploymentError("The selected stack did not complete planning successfully in this run attempt.")
    if not all(fresh(value, now) for value in (run["run_started_at"], artifact["created_at"])):
        raise DeploymentError("The OpenTofu plan has expired. Generate and review a fresh plan.")
    reject_superseded(root, run, artifact)
    return artifact, expected, run["run_started_at"]


def reject_superseded(root, selected_run, selected_artifact):
    from stacks import load_stacks

    aliases = [stack["id"] for stack in load_stacks().values()
               if stack["state_identity"] == os.environ["STATE_IDENTITY"]]
    names = re.compile(rf"(?:{'|'.join(map(re.escape, aliases))})-plan-[1-9][0-9]*")
    selected_time = datetime.fromisoformat(selected_artifact["created_at"].replace("Z", "+00:00"))
    workflow = Path(WORKFLOW).name
    sha = selected_run["head_sha"]
    for run in paginated(f"{root}/workflows/{workflow}/runs?branch=main&head_sha={sha}&per_page=100", "workflow_runs"):
        if run["event"] not in {"push", "workflow_dispatch"} or run["head_sha"] != sha:
            continue
        for artifact in paginated(f"{root}/runs/{run['id']}/artifacts?per_page=100", "artifacts"):
            if (
                artifact["id"] != selected_artifact["id"] and names.fullmatch(artifact["name"])
                and datetime.fromisoformat(artifact["created_at"].replace("Z", "+00:00")) >= selected_time
            ):
                raise DeploymentError("A newer or simultaneous plan for this state supersedes the reviewed artifact.")


def check_policy(policy):
    from plan_policy import profile_settings
    from stacks import load_profiles, load_stacks

    profile = load_stacks()[os.environ["STACK_ID"]]["credential_profile"]
    settings = profile_settings(profile)
    event = os.environ["GITHUB_EVENT_NAME"]
    # Only a reviewed push checks the preview-specific repository-risk command.
    if policy == "repository-risk" and event == "push" and load_profiles()[profile].get("policy", {}).get("elevated"):
        return
    if policy not in settings.apply_policies:
        raise DeploymentError(settings.unsupported_apply)
    if event == "workflow_dispatch":
        mode = deployment_mode()
        # Plan-only artifacts can be validated. The final mode gate still prevents apply.
        if mode != "plan-only":
            require_event(mode, event)
    if event == "push" or policy == "routine" and settings.manual_apply:
        return
    if not settings.manual_apply:
        raise DeploymentError(settings.unsupported_apply)
    # Deletes and replacements need an opt-in: the manual dispatch's confirmation, or on some profiles only the
    # PR preview's exact opt-in, which only the automatic apply after a merge checks.
    if settings.manual_delete_block:
        raise DeploymentError(settings.manual_delete_block)
    if event == "workflow_dispatch" and (
        os.environ.get("ALLOW_DELETE") != "true" or os.environ.get("GITHUB_RUN_ATTEMPT") != "1"
    ):
        raise DeploymentError("Start a new manual dispatch and explicitly confirm the deletes in the selected plan.")


def fetch(destination, now=None):
    now = now or datetime.now(timezone.utc)
    artifact, expected, started_at = validate_artifact(now)
    root = f"repos/{os.environ['GITHUB_REPOSITORY']}/actions"
    bundle = download(f"{root}/artifacts/{artifact['id']}/zip")
    if artifact["digest"] != "sha256:" + sha256(bundle):
        raise DeploymentError("The saved plan archive did not match GitHub's artifact digest.")
    with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
        entries = sorted(archive.namelist())
        if entries == ["provenance.json"]:
            raise DeploymentError("This stack has zero changes or is blocked by the apply policy.")
        if entries != ["plan.tfplan", "provenance.json"]:
            raise DeploymentError("The saved plan archive contains unexpected entries.")
        metadata = json.loads(archive.read("provenance.json"))
        plan = archive.read("plan.tfplan")
    if any(metadata.get(key) != value for key, value in expected.items()) or metadata["plan_sha256"] != sha256(plan):
        raise DeploymentError("Saved plan provenance or content did not match the selected artifact.")
    check_encryption(plan)
    check_policy(metadata["policy"])
    times = (started_at, artifact["created_at"], metadata["created_at"])
    if not all(fresh(timestamp, now) for timestamp in times):
        raise DeploymentError("The OpenTofu plan has expired. Generate and review a fresh plan.")
    current_main()
    Path(destination, "plan.tfplan").write_bytes(plan)
    receipt = {
        "timestamps": times, "plan_sha256": metadata["plan_sha256"], "artifact_id": artifact["id"],
        "fingerprint": metadata["fingerprint"], "policy": metadata["policy"],
    }
    Path(destination, "receipt.json").write_text(json.dumps(receipt) + "\n")


MODES = {
    "plan-only": set(),
    "manual": {"workflow_dispatch"},
    "push-only": {"push"},
    "automatic": {"workflow_dispatch", "push"},
}


def deployment_modes():
    from stacks import client_config_path

    try:
        config = json.loads(client_config_path().read_text())
    except FileNotFoundError:
        config = {}
    settings = config.get("deployment", {}) if isinstance(config, dict) else None

    if not isinstance(settings, dict) or set(settings) - {"default", "stacks"}:
        raise DeploymentError("Invalid deployment settings.")
    default = settings.get("default", "plan-only")
    overrides = settings.get("stacks", {})
    if not isinstance(default, str) or default not in MODES or not isinstance(overrides, dict) or any(
        not isinstance(mode, str) or mode not in MODES or not MODES[mode] <= MODES[default] for mode in overrides.values()
    ):
        raise DeploymentError("Stack deployment modes may only restrict the repository default.")
    if overrides:
        from stacks import load_stacks

        unknown = overrides.keys() - load_stacks().keys()
        if unknown:
            raise DeploymentError("Unknown deployment stacks: " + ", ".join(sorted(unknown)))
    return default, overrides


def gate(directory):
    """Only release the matrix after every registered stack has a reviewed result."""
    from stacks import load_stacks

    default, overrides = deployment_modes()
    selected = []
    held = []
    for name, stack in load_stacks().items():
        try:
            result = json.loads((Path(directory) / f"{name}.json").read_text())
            if not isinstance(result, list):
                raise ValueError
            policy, authorized, artifact = result
            if not re.fullmatch(r"[1-9][0-9]*", artifact):
                raise ValueError
        except (OSError, TypeError, ValueError):
            held.append(f"{name}: missing or invalid plan result")
            continue
        if policy == "no-changes" and authorized == "true":
            continue
        if policy not in ("routine", "delete", "repository-risk") or authorized != "true":
            held.append(f"{name}: plan blocked or unmatched by review")
        elif "push" in MODES[overrides.get(name, default)]:
            selected.append({**stack, "artifact_id": artifact})
        else:
            print(f"{name}: deployment restricted to {overrides.get(name, default)}.")
    if held:
        raise DeploymentError("\n".join(held + ["Automatic apply held. Review fresh plans for all stacks."]))
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        print(f"count={len(selected)}", file=output)
        print("matrix=" + json.dumps({"include": selected}), file=output)


def deployment_mode():
    default, overrides = deployment_modes()
    return overrides.get(os.environ["STACK_ID"], default)


def check_mode():
    require_event(deployment_mode(), os.environ["GITHUB_EVENT_NAME"])


def require_event(mode, event):
    if event not in MODES[mode]:
        raise DeploymentError(f"Deployment mode is {mode}. Check the client deployment settings.")


def ready(directory):
    artifact, _, _ = validate_artifact(datetime.now(timezone.utc))
    receipt = json.loads(Path(directory, "receipt.json").read_text())
    if (
        receipt["artifact_id"] != artifact["id"]
        or receipt["plan_sha256"] != sha256(Path(directory, "plan.tfplan").read_bytes())
    ):
        raise DeploymentError("The validated saved plan changed before apply.")
    now = datetime.now(timezone.utc)
    if not all(fresh(timestamp, now) for timestamp in receipt["timestamps"]):
        raise DeploymentError("The OpenTofu plan expired before apply. Generate and review a fresh plan.")
    check_policy(receipt["policy"])
    check_mode()
    from merge_approval import Hold, PreviewError, verify_approval

    try:
        verify_approval(receipt["fingerprint"], receipt["policy"])
    except (Hold, PreviewError) as error:
        raise DeploymentError(str(error)) from error
    current_main()


if __name__ == "__main__":
    try:
        command, *args = sys.argv[1:]
        {"check-mode": check_mode, "gate": gate, "current-main": current_main, "record": record, "fetch": fetch, "ready": ready}[command](*args)
    except DeploymentError as error:
        sys.exit(str(error))
    except (KeyError, TypeError, ValueError, OSError, subprocess.CalledProcessError, zipfile.BadZipFile):
        sys.exit("OpenTofu plan provenance could not be verified. Generate and review a fresh plan.")
