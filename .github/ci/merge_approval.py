#!/usr/bin/env python3
"""Authorize a post-merge plan using the exact published PR preview."""

from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import zipfile

from deployment import DeploymentError, download, paginated, sha256
from preview import (
    DIGEST, SHA, PreviewError, api, delete_opt_in, eligible, event, existing_comment, output, parse_evidence,
    preview_header, preview_section, repository_risk_opt_in, retained, stack_preview_id, timestamp,
)
from stacks import load_stacks


PREVIEW_WORKFLOW = ".github/workflows/opentofu-preview.yml"


class Hold(Exception):
    """The stack lacks verified review evidence."""


def merged_pull(repo, after):
    dispatch = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    if not dispatch:
        push = event()
        if push["ref"] != "refs/heads/main" or push["after"] != after or push.get("forced"):
            raise Hold("The main push does not identify a normal merge transition.")
    candidates = []
    repo_id = int(os.environ["GITHUB_REPOSITORY_ID"])
    for item in paginated(f"{repo}/commits/{after}/pulls?per_page=100"):
        pull = api(f"{repo}/pulls/{int(item['number'])}")
        if (
            pull["merged"] is True and pull["merge_commit_sha"] == after
            and pull["base"]["ref"] == "main" and (pull["base"]["repo"] or {}).get("id") == repo_id
        ):
            candidates.append(pull)
    if len(candidates) != 1:
        raise Hold("The main push does not identify exactly one merged PR.")
    pull = candidates[0]
    head = pull["head"]["sha"]
    commit = api(f"{repo}/git/commits/{after}")
    parents = [parent["sha"] for parent in commit["parents"]]
    # Dispatch has no push payload. The preview must still prove the first parent and exact tree.
    if not parents:
        raise Hold("The selected commit has no merge base.")
    before = parents[0] if dispatch else push["before"]
    tree = commit["tree"]["sha"]
    if (
        (pull["head"]["repo"] or {}).get("id") != repo_id
        or not re.fullmatch(SHA, before) or before == "0" * 40
        or not re.fullmatch(SHA, head) or not re.fullmatch(SHA, tree)
        or parents not in ([before, head], [before])
    ):
        raise Hold("The merge parents or same-repository PR head could not be verified.")
    # A one-parent commit also needs the exact preview tree below. Multi-commit rebases fail the parent check above.
    return pull, before, head, tree


def reviewed_preview(repo, pull, base, head, tree, stack, digest, now, delete=False, repository_risk=False, status="changes"):
    root = f"repos/{repo}/actions"
    number = int(pull["number"])
    comment = existing_comment(repo, number)
    evidence = parse_evidence(comment["body"]) if comment else None
    if not evidence or (evidence["base"], evidence["head"], evidence["tree"]) != (base, head, tree):
        raise Hold("The published PR preview does not match the exact merged configuration.")
    run_id, attempt = evidence["run_id"], evidence["run_attempt"]
    stack_id = stack["id"]
    preview_id = stack_preview_id(head, base, run_id, attempt, stack_id, digest)
    if evidence["stacks"].get(stack_id) != {
        "status": status, "state_identity": stack["state_identity"],
        "fingerprint": digest, "preview_id": preview_id,
    }:
        raise Hold("The fresh plan differs from the published preview or cannot be compared safely.")

    workflow = api(f"{root}/workflows/opentofu-preview.yml")
    run = api(f"{root}/runs/{run_id}")
    repo_id = int(os.environ["GITHUB_REPOSITORY_ID"])
    on_main = run["event"] == "push" and (run["head_branch"], run["head_sha"]) == ("main", base)
    if run["event"] == "pull_request_target" and run["head_sha"] == head:
        associated = run["pull_requests"]
        # GitHub can drop this association after merge. The run-scoped artifact
        # and exact test merge parents below still bind the preview to this PR.
        on_main = (not associated and run["head_branch"] == pull["head"]["ref"]) or any(
            pr["number"] == number and (pr["base"]["ref"], pr["base"]["sha"]) == ("main", base)
            and pr["base"]["repo"]["id"] == repo_id and pr["head"]["repo"]["id"] == repo_id
            and pr["head"]["sha"] == head for pr in associated
        )
    published = timestamp(comment["updated_at"])
    if (
        not on_main or workflow["path"] != PREVIEW_WORKFLOW or run["path"] != PREVIEW_WORKFLOW
        or run["id"] != run_id or run["workflow_id"] != workflow["id"] or run["run_attempt"] != attempt
        or run["repository"]["id"] != repo_id or run["head_repository"]["id"] != repo_id
        or run["status"] != "completed" or run.get("conclusion") != "success"
        or not timestamp(run["run_started_at"]) <= published <= timestamp(run["updated_at"])
        or timestamp(run["updated_at"]) > now
    ):
        raise Hold("The preview workflow run or publication time could not be verified.")

    name = f"preview-{number}-{attempt}-{stack_id}"
    artifacts = paginated(f"{root}/runs/{run_id}/artifacts?name={name}&per_page=100", "artifacts")
    if len(artifacts) != 1:
        raise Hold("The exact preview artifact is missing or ambiguous.")
    artifact = artifacts[0]
    if (
        artifact["name"] != name or not retained(artifact, now)
        or not timestamp(run["run_started_at"]) <= timestamp(artifact["created_at"]) <= published
    ):
        raise Hold("The preview artifact is stale or belongs to another run attempt.")
    archive = download(f"{root}/artifacts/{int(artifact['id'])}/zip")
    if artifact["digest"] != "sha256:" + sha256(archive):
        raise Hold("The preview artifact digest changed.")
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        if bundle.namelist() != ["preview.json"] or bundle.getinfo("preview.json").file_size > 120_000:
            raise Hold("The preview artifact contains unexpected entries.")
        result = json.loads(bundle.read("preview.json"))
    if (result["tree"], result["status"], result["fingerprint"], result.get("delete", False),
        result.get("repository_risk", False)) != (tree, status, digest, delete, repository_risk):
        raise Hold("The workflow artifact does not match the preview evidence.")
    merge = api(f"repos/{repo}/git/commits/{evidence['merge']}")
    if [parent["sha"] for parent in merge["parents"]] != [base, head] or merge["tree"]["sha"] != tree:
        raise Hold("The preview test merge does not prove the exact base, head, and merged tree.")
    header = "\n\n".join(preview_header(repo, head, base, run_id, attempt))
    section = "\n\n".join(preview_section(stack_id, status, result["summary"], digest, preview_id, delete, repository_risk))
    visible = comment["body"].partition("\n\n")[2]
    if (
        not visible.startswith(header + "\n\n") or f"\n\n{section}\n\n" not in visible + "\n\n"
        or visible.count(f"\n\n#### {stack_id} · ") != 1
    ):
        raise Hold("The visible PR plan does not match the trusted preview artifact.")
    return timestamp(run["updated_at"]), preview_id


def unedited_node(item, node_type, **fields):
    # GraphQL reports edits even if the REST timestamps fall in the same second.
    response = api(
        "graphql", "--raw-field",
        f"query=query($id: ID!) {{ node(id: $id) {{ ... on {node_type} "
        f"{{ id body lastEditedAt {' '.join(fields)} }} }} }}",
        "--raw-field", f"id={item['node_id']}",
    )
    return not response.get("errors") and response["data"]["node"] == {
        "id": item["node_id"], "body": item["body"], "lastEditedAt": None, **fields,
    }


def approved(repo, pull, head, published, opt_in=None):
    operation = "public repository creations, visibility changes, and deletes" if (
        opt_in and opt_in.startswith("/opentofu-allow-repository-risk ")
    ) else "deletes"
    merged = timestamp(pull["merged_at"])
    if published >= merged:
        raise Hold("The matching preview was not published before the merge.")
    if opt_in is None and pull["user"]["id"] == pull["merged_by"]["id"] and eligible(repo, pull["merged_by"]):
        return "Authorized maintainer merged their own PR."
    latest = {}
    for review in paginated(f"repos/{repo}/pulls/{int(pull['number'])}/reviews?per_page=100"):
        if review["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            # REST returns reviews in chronological order. A dismissal removes the earlier approval.
            latest[review["user"]["id"]] = review
    if any(
        review["state"] == "APPROVED" and review["commit_id"] == head
        and published < timestamp(review["submitted_at"]) < merged
        and review["user"]["id"] != pull["user"]["id"]
        and (opt_in is None or opt_in in (review["body"] or "").splitlines())
        and eligible(repo, review["user"]) and (opt_in is None or unedited_node(review, "PullRequestReview", state="APPROVED"))
        for review in latest.values()
    ):
        if opt_in is not None:
            return f"Eligible approving review explicitly authorizes the matching {operation}."
        return "Eligible approval matches the PR revision and stack preview."
    if opt_in is not None:
        if pull["user"]["id"] == pull["merged_by"]["id"] and any(
            comment["user"]["id"] == pull["user"]["id"] and (comment["body"] or "").strip() == opt_in
            and published < timestamp(comment["created_at"]) == timestamp(comment["updated_at"]) < merged
            and eligible(repo, comment["user"]) and unedited_node(comment, "IssueComment")
            for comment in paginated(f"repos/{repo}/issues/{int(pull['number'])}/comments?per_page=100")
        ):
            return f"Eligible author comment explicitly authorizes the matching {operation}."
        raise Hold(f"No current eligible approving review or author comment explicitly authorizes these {operation}.")
    raise Hold("No current eligible approval matches this revision and published stack preview.")


def verify_approval(digest, policy):
    if policy not in {"routine", "delete", "repository-risk", "no-changes"}:
        raise Hold("The fresh plan contains operations outside the approval policy.")
    if not isinstance(digest, str) or not re.fullmatch(DIGEST, digest):
        raise Hold("The fresh plan has no comparable fingerprint.")
    repo = os.environ["GITHUB_REPOSITORY"]
    stack = load_stacks()[os.environ["STACK_ID"]]
    pull, base, head, tree = merged_pull(f"repos/{repo}", os.environ["GITHUB_SHA"])
    published, preview_id = reviewed_preview(
        repo, pull, base, head, tree, stack, digest, datetime.now(timezone.utc),
        delete=policy == "delete", repository_risk=policy == "repository-risk",
        status="no-changes" if policy == "no-changes" else "changes",
    )
    opt_in = None
    if policy == "delete":
        opt_in = delete_opt_in(stack["id"], preview_id)
    elif policy == "repository-risk":
        opt_in = repository_risk_opt_in(stack["id"], preview_id)
    return approved(repo, pull, head, published, opt_in)


def approval_for_artifact(provenance_path):
    result = False
    try:
        provenance = json.loads(Path(provenance_path).read_text())
        explanation = verify_approval(provenance["fingerprint"], provenance["policy"])
        result = True
    except (DeploymentError, Hold, PreviewError) as error:
        explanation = str(error)
    except (KeyError, TypeError, ValueError, OSError, subprocess.CalledProcessError, zipfile.BadZipFile):
        explanation = "GitHub could not verify the exact PR, preview, or review evidence."
    print(
        f"\nPlan review {'authorized' if result else 'held'}. {explanation}",
    )
    output("authorized", str(result).lower())


if __name__ == "__main__":
    approval_for_artifact(sys.argv[1])
