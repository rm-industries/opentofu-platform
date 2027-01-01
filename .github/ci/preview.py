#!/usr/bin/env python3
"""Gate, render, and publish the automatic stack preview."""

import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import quote

from deployment import paginated, sha256
from plan_policy import profile_settings, rollout_policy
from stacks import ID, RegistrationError, default_profile, load_profiles, load_stacks, stack_entry, validate_bindings

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from plan_fingerprint import fingerprint, read_plan
from plan_rendering import PreviewError, render


MARKER = "<!-- opentofu-preview -->"
BOT_ID = 41898282
SHA = r"[a-f0-9]{40}"
DIGEST = r"[a-f0-9]{64}"
LIMIT = 60_000
MAX_REJECTED = 20
REGISTRY_FILE = "opentofu-stacks.json"
# Preview jobs only ever receive the plan environment. The apply environment is never part of the matrix.
PREVIEW_FIELDS = ("id", "root", "state_identity", "state_group", "credential_profile", "plan_environment")
UNREADABLE_REGISTRY = (
    "The test merge's stack registry is not a readable JSON object, so no new stack is previewed. "
    "Stacks already registered on `main` are still previewed."
)
INVALID_ENTRY = (
    "This new registry entry is invalid, so it was not planned. It needs a well-formed ID and state identity, "
    "a root under `stacks/`, and a credential profile defined on `main`."
)
# Paths in a client repository that change how previews and plans behave. A preview always runs main's
# workflows, platform tag and client configuration, so a PR that changes these together with stack configuration
# would be judged by the wrong policy. Credential profiles are not among them: they reach a client only through the
# pinned platform tag. The stack registry has its own new-stack rules and is not one of them either.
BEHAVIOUR_INPUTS = ("opentofu-client.json",)
# A workflow file is a behaviour input only when it is an OpenTofu caller: its base or head content calls the
# platform's reusable workflows. Unrelated workflows, such as a site build, are not.
WORKFLOW_DIRECTORY = ".github/workflows/"
PLATFORM_WORKFLOWS = "rm-industries/opentofu-platform/.github/workflows/"
# Shared modules configure every stack that uses them.
SHARED_CONFIGURATION = ("modules/",)
MAX_LISTED_PATHS = 20
# How long select waits for GitHub to rebuild a PR's test merge: about two minutes, well inside the job's timeout.
POLL_ATTEMPTS = 24
CONFLICT = "This PR has merge conflicts with `main`. Resolve the merge conflicts to get a new preview."
STALE_TEST_MERGE = (
    "GitHub has not rebuilt this PR's test merge against the current `main`, so no plan was started. "
    "Update the PR branch (for example with **Update branch**) to get a new preview."
)
COLLIDING_ENTRY = (
    "This new stack was not planned. Its root or state identity is already used by a stack on `main` "
    "or by another new stack in this PR. Give each stack a unique root and state identity."
)


def api(endpoint, *args):
    result = subprocess.run(
        ["gh", "api", endpoint, *args], capture_output=True, check=True, text=True,
    )
    return json.loads(result.stdout) if result.stdout else None


def output(name, value):
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
        print(f"{name}={value}", file=stream)


def compact(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def stack_preview_id(head, base, run_id, attempt, name, digest):
    return sha256(compact([head, base, run_id, attempt, name, digest]).encode())


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def retained(artifact, now):
    return artifact["expired"] is False and now < timestamp(artifact["expires_at"])


def parse_evidence(body):
    lines = body.splitlines()
    if len(lines) < 2 or lines[0] != MARKER:
        return None
    match = re.fullmatch(r"<!-- opentofu-evidence (.+) -->", lines[1])
    if not match:
        return None
    try:
        evidence = json.loads(match[1])
        if (
            evidence["version"] == 1 and all(
                re.fullmatch(SHA, evidence[field]) for field in ("head", "base", "merge", "tree")
            )
            and all(type(evidence[field]) is int and evidence[field] > 0 for field in ("run_id", "run_attempt"))
            and isinstance(evidence["stacks"], dict)
        ):
            return evidence
    except (KeyError, TypeError, ValueError):
        pass
    return None


def is_preview_comment(comment):
    user = comment["user"]
    return (
        user["login"] == "github-actions[bot]" and user["type"] == "Bot"
        and user["id"] == BOT_ID and comment["body"].startswith(MARKER + "\n")
    )


def existing_comment(repo, number):
    comments = [comment for comment in paginated(f"repos/{repo}/issues/{number}/comments") if is_preview_comment(comment)]
    if len(comments) > 1:
        raise PreviewError("Multiple automation preview comments need maintainer review.")
    return comments[0] if comments else None


def save_comment(repo, number, previous, body):
    if previous:
        endpoint, method = f"repos/{repo}/issues/comments/{int(previous['id'])}", "PATCH"
    else:
        endpoint, method = f"repos/{repo}/issues/{number}/comments", "POST"
    api(endpoint, "--method", method, "--raw-field", f"body={body}")


def event():
    return json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())


def targets():
    repo = os.environ["GITHUB_REPOSITORY"]
    if os.environ["GITHUB_EVENT_NAME"] == "pull_request_target":
        pulls = [event()["pull_request"]]
    else:
        pulls = paginated(f"repos/{repo}/pulls?state=open&per_page=100")
    repo_id = int(os.environ["GITHUB_REPOSITORY_ID"])
    matches = [
        {"number": int(pull["number"])} for pull in pulls
        if (pull["head"]["repo"] or {}).get("id") == repo_id
    ]
    output("matrix", compact({"include": matches}))
    output("any", str(bool(matches)).lower())


def eligible(repo, user):
    if user["type"] != "User":
        return False
    permission = api(f"repos/{repo}/collaborators/{quote(user['login'], safe='')}/permission")
    return permission["user"]["id"] == user["id"] and permission["permission"] in {"admin", "maintain", "write"}


def live_pull(repo, number):
    pull = api(f"repos/{repo}/pulls/{number}")
    repo_id = int(os.environ["GITHUB_REPOSITORY_ID"])
    base = api(f"repos/{repo}/git/ref/heads/main")["object"]["sha"]
    head = pull["head"]["sha"]
    if (
        pull["state"] != "open"
        or (pull["base"]["repo"] or {}).get("id") != repo_id
        or not re.fullmatch(SHA, base) or not re.fullmatch(SHA, head)
        or base != os.environ["GITHUB_SHA"]
    ):
        return None
    if os.environ["GITHUB_EVENT_NAME"] == "pull_request_target":
        snapshot = event()
        if snapshot["pull_request"]["head"]["sha"] != head:
            return None
    same_repo = (pull["head"]["repo"] or {}).get("id") == repo_id
    trusted = pull["base"]["ref"] == "main" and same_repo and eligible(repo, pull["user"])
    if trusted and os.environ["GITHUB_EVENT_NAME"] == "pull_request_target":
        trusted = eligible(repo, snapshot["sender"])
    return pull, head, base, trusted


def context():
    number = os.environ["PR_NUMBER"]
    if (
        not re.fullmatch(r"[1-9][0-9]*", number) or os.environ["GITHUB_REF"] != "refs/heads/main"
        or os.environ["GITHUB_EVENT_NAME"] not in {"push", "pull_request_target"}
    ):
        raise PreviewError("The preview must originate from trusted main for a specific pull request.")
    return os.environ["GITHUB_REPOSITORY"], number


def proposed_registry(repo, merge):
    """Read the stack registry at the verified test merge commit, or None when it is not a JSON object."""
    try:
        response = api(f"repos/{repo}/contents/{REGISTRY_FILE}?ref={merge}")
        if response["encoding"] != "base64":
            return None
        registry = json.loads(base64.b64decode(response["content"]))
    except (subprocess.CalledProcessError, KeyError, TypeError, ValueError):
        return None
    return registry if isinstance(registry, dict) else None


def checkout_registry(checkout):
    try:
        registry = json.loads((Path(checkout) / REGISTRY_FILE).read_text())
    except (OSError, ValueError):
        return None
    return registry if isinstance(registry, dict) else None


def entry_label(name):
    return f"`{name}`" if isinstance(name, str) and len(name) <= 64 and re.fullmatch(ID, name) else "Malformed stack ID"


def preview_stacks(proposed, current=None):
    """Return main's stacks plus valid new stacks from the test merge, and the rejected new entries.

    Main's registry and credential profiles are authoritative. The PR can only add IDs that main lacks.
    It can never change or remove an entry main already has.
    """
    if current is None:
        current = load_stacks()
    planned = dict(current)
    profiles = load_profiles()
    default = default_profile(profiles)
    if proposed is None:
        if default:
            raise PreviewError("Restore a readable opentofu-stacks.json object.")
        return planned, [(f"`{REGISTRY_FILE}`", UNREADABLE_REGISTRY)]
    if default and current.keys() - proposed.keys():
        raise PreviewError("Restore existing stack bindings before adding stacks.")
    rejected, candidates = [], {}
    for name, entry in proposed.items():
        if name in current and not default:
            continue
        try:
            # The root directory exists only in the test merge, so preview-stack.sh checks it before planning.
            stack = stack_entry(name, entry, profiles, None, default)
            if default and set(entry) - {"root", "state_identity", "credential_profile"}:
                raise PreviewError(f"{name}: remove unsupported stack settings.")
            if name in current:
                if stack != current[name]:
                    raise PreviewError(f"{name}: restore the registered root, state and credential binding.")
            elif not default and "variables" in profiles[stack["credential_profile"]]:
                raise ValueError("New stacks need an approved default for custom credentials.")
            elif default and stack["credential_profile"] != default:
                raise PreviewError(f"{name}: omit credential_profile to inherit the approved default.")
            else:
                candidates[name] = stack
        except (AttributeError, KeyError, TypeError, ValueError):
            if default:
                raise PreviewError(f"{entry_label(name)}: check the ID, root, state_identity and credential_profile.")
            rejected.append((entry_label(name), INVALID_ENTRY))
    if default:
        planned.update(candidates)
        validate_bindings(planned)
        return planned, rejected
    for name, stack in candidates.items():
        others = [*current.values(), *(other for key, other in candidates.items() if key != name)]
        if any(stack[field] == other[field] for other in others for field in ("root", "state_identity")):
            rejected.append((entry_label(name), COLLIDING_ENTRY))
        else:
            planned[name] = stack
    return planned, rejected


def changed_files(repo, number, pull):
    """Every file the PR adds, changes, removes or renames. Fails closed when GitHub truncates the list."""
    files = paginated(f"repos/{repo}/pulls/{number}/files?per_page=100")
    paths = [file.get("filename") for file in files]
    if (
        len(files) != pull["changed_files"]
        or any(not isinstance(path, str) or not path for path in paths)
        or len(set(paths)) != len(paths)
        or any(file.get("status") == "renamed" and not file.get("previous_filename") for file in files)
    ):
        raise PreviewError("GitHub did not list every changed file, so the policy-first rule cannot be checked.")
    return files


def file_sides(file):
    """The (path, side) pairs a changed file exists at: the base before the change and the head after it."""
    sides = []
    if file.get("status") != "added":
        sides.append((file.get("previous_filename") or file["filename"], "base"))
    if file.get("status") != "removed":
        sides.append((file["filename"], "head"))
    if any(not isinstance(path, str) for path, _ in sides):
        raise PreviewError("GitHub returned an unreadable path, so the policy-first rule cannot be checked.")
    return sides


def calls_platform(repo, path, ref):
    try:
        response = api(f"repos/{repo}/contents/{quote(path, safe='/')}?ref={ref}")
        if response["encoding"] != "base64":
            raise ValueError(path)
        content = base64.b64decode(response["content"]).decode()
    except (subprocess.CalledProcessError, KeyError, TypeError, ValueError):
        raise PreviewError(
            f"OpenTofu preview could not read the changed workflow `{path}`, so the policy-first rule cannot be "
            "checked."
        ) from None
    return PLATFORM_WORKFLOWS.lower() in content.lower()


def policy_first_conflict(repo, files, refs, stacks, proposed):
    """The behaviour inputs and the stack configuration a PR changes, when it changes both.

    Stack configuration includes the registry, shared modules and roots named by main or the test merge,
    including rejected entries.
    """
    roots = {stack["root"] for stack in stacks.values()}
    roots.update(
        entry["root"] for entry in (proposed or {}).values()
        if isinstance(entry, dict) and isinstance(entry.get("root"), str)
    )
    prefixes = (*SHARED_CONFIGURATION, *(root.rstrip("/") + "/" for root in roots if root.strip("/")))
    paths = sorted({path for file in files for path, _ in file_sides(file)})
    configuration = [path for path in paths if path == REGISTRY_FILE or path.startswith(prefixes)]
    if not configuration:
        return None
    behaviour = {path for path in paths if path in BEHAVIOUR_INPUTS}
    behaviour.update(
        path for file in files for path, side in file_sides(file)
        if path.startswith(WORKFLOW_DIRECTORY) and calls_platform(repo, path, refs[side])
    )
    return (sorted(behaviour), configuration) if behaviour else None


def listed(paths):
    lines = [f"- `{path}`" for path in paths[:MAX_LISTED_PATHS]]
    if len(paths) > MAX_LISTED_PATHS:
        lines.append(f"- and {len(paths) - MAX_LISTED_PATHS} more")
    return "\n".join(lines)


def block_policy_first(repo, number, previous, head, base, conflict):
    behaviour, configuration = conflict
    body = "\n\n".join([
        f"{MARKER}\n### OpenTofu preview blocked: land the policy change first",
        f"Current head `{head}` · Base `{base}`",
        "Previews and plans run the workflows, platform tag and client configuration from `main`, so this PR "
        "would be judged by the policy it replaces. Merge the behaviour change in its own PR, then update this PR "
        "with only the stack configuration.",
        "Behaviour inputs (workflows, client configuration, credential profiles):\n" + listed(behaviour),
        "Stack configuration:\n" + listed(configuration),
    ])
    if not previous or previous["body"] != body:
        save_comment(repo, number, previous, body)
    raise PreviewError(
        "This PR changes behaviour inputs and stack configuration together: land the policy change first. "
        f"Behaviour inputs: {', '.join(behaviour)}. Stack configuration: {', '.join(configuration)}."
    )


def evidence_retained(repo, number, evidence, stacks):
    if evidence["stacks"].keys() != stacks.keys() or any(
        result["status"] not in {"changes", "no-changes"} or result["state_identity"] != stacks[name]["state_identity"]
        for name, result in evidence["stacks"].items()
    ):
        return False
    run_id, attempt = evidence["run_id"], evidence["run_attempt"]
    root = f"repos/{repo}/actions/runs/{run_id}"
    run = api(root)
    if run["run_attempt"] != attempt or run.get("conclusion") in {"cancelled", "timed_out", "stale"}:
        return False
    artifacts = paginated(f"{root}/artifacts?per_page=100", "artifacts")
    now = datetime.now(timezone.utc)
    names = {f"preview-{number}-{attempt}-{name}" for name in stacks}
    matches = [artifact for artifact in artifacts if artifact["name"] in names]
    return (
        len(matches) == len(names) and {artifact["name"] for artifact in matches} == names
        and all(retained(artifact, now) for artifact in matches)
    )


def poll_seconds():
    # Tests shorten the wait. A caller can't set this: a reusable workflow's steps don't inherit the caller's env.
    return float(os.environ.get("PREVIEW_POLL_SECONDS", "5"))


def base_unchanged_edit():
    """True for an `edited` event that changed only the PR's title or body, which no preview reads."""
    if os.environ["GITHUB_EVENT_NAME"] != "pull_request_target":
        return False
    snapshot = event()
    return snapshot.get("action") == "edited" and "base" not in (snapshot.get("changes") or {})


def select():
    repo, number = context()
    if base_unchanged_edit():
        return
    live = live_pull(repo, number)
    if not live:
        return
    pull, head, base, trusted = live
    previous = existing_comment(repo, number)
    evidence = parse_evidence(previous["body"]) if previous else None
    if not trusted:
        if previous:
            reason = (
                "This revision has credential-free validation only." if pull["base"]["ref"] == "main"
                else "OpenTofu previews require a PR targeting main."
            )
            mark_stale(repo, number, previous, head, base, reason)
        return

    # GitHub computes the test merge asynchronously after the head or main changes, and can briefly report one built
    # on the previous main tip. Wait a bounded time for a test merge of exactly main and the PR head. A merge
    # conflict is final, so it is not waited on.
    for _ in range(POLL_ATTEMPTS):
        if pull["mergeable"] is False or test_merge_ready(repo, pull, base, head):
            break
        time.sleep(poll_seconds())
        live = live_pull(repo, number)
        if not live or live[1:] != (head, base, True):
            return
        pull = live[0]
    merge = pull["merge_commit_sha"]
    if not test_merge_ready(repo, pull, base, head):
        if previous:
            mark_stale(repo, number, previous, head, base, CONFLICT if pull["mergeable"] is False else STALE_TEST_MERGE)
        return
    proposed = proposed_registry(repo, merge)
    stacks = load_stacks()
    conflict = policy_first_conflict(
        repo, changed_files(repo, number, pull), {"base": base, "head": head}, stacks, proposed,
    )
    if conflict:
        block_policy_first(repo, number, previous, head, base, conflict)
    stacks, rejected = preview_stacks(proposed, stacks)
    if not stacks and not rejected:
        # No stack is registered on main or added by this PR, so there is nothing to preview.
        return
    if (
        evidence and (evidence["head"], evidence["base"], evidence["merge"]) == (head, base, merge)
        and evidence_retained(repo, number, evidence, stacks)
    ):
        return
    if previous:
        mark_stale(repo, number, previous, head, base, "A replacement preview is pending.")
    output("head", head)
    output("base", base)
    output("merge", merge)
    output("matrix", compact({"include": [
        {field: stack[field] for field in PREVIEW_FIELDS} for stack in stacks.values()
    ]}))
    output("count", str(len(stacks)))


def mark_stale(repo, number, previous, head, base, reason):
    body = f"{MARKER}\n### OpenTofu preview is stale\n\nCurrent head `{head}` · Base `{base}`\n\n{reason}"
    if previous["body"] != body:
        save_comment(repo, number, previous, body)


def recheck():
    repo, number = context()
    live = live_pull(repo, number)
    if (
        not live or live[1:] != (os.environ["PREVIEW_HEAD"], os.environ["PREVIEW_BASE"], True)
        or live[0]["mergeable"] is not True
        or live[0]["merge_commit_sha"] != os.environ["PREVIEW_MERGE"]
    ):
        raise PreviewError("The eligible PR head, main tip, or test merge advanced.")
    return repo, number


def verify_merge(checkout):
    merge, base, head = subprocess.check_output(
        ["git", "-C", checkout, "show", "-s", "--format=%H %P", "HEAD"], text=True,
    ).split()
    if (merge, base, head) != tuple(os.environ[f"PREVIEW_{name}"] for name in ("MERGE", "BASE", "HEAD")):
        raise PreviewError("The test merge does not have the exact main and PR parents.")
    tree = subprocess.check_output(["git", "-C", checkout, "rev-parse", "HEAD^{tree}"], text=True).strip()
    if not re.fullmatch(SHA, tree):
        raise PreviewError("The test merge tree is invalid.")
    return tree


def stack_preview(filename, checkout):
    tree = verify_merge(checkout)
    stack = preview_stacks(checkout_registry(checkout))[0][os.environ["STACK_ID"]]
    plan = read_plan(filename)
    resources = plan.get("resource_changes", [])
    output_changes = sum(change["actions"] != ["no-op"] for change in plan.get("output_changes", {}).values())
    changes = (
        any(
            resource.get("previous_address") or resource["change"]["actions"] != ["no-op"]
            for resource in resources
        )
        or output_changes
    )
    profile = stack["credential_profile"]
    policy = rollout_policy(plan, profile)
    summary = render(filename, profile=profile)
    block_reason = profile_settings(profile).block_reason
    if block_reason and changes and policy == "blocked":
        summary += f"\n{block_reason}\n"
    if output_changes:
        from reviewed_plan import render_output_changes

        summary += "\n\n" + render_output_changes(plan)
    try:
        digest = fingerprint(filename, stack["state_identity"], os.environ["TF_VAR_shared_state_passphrase"], profile)
    except PreviewError as error:
        summary += f"\nApply is blocked. {error}\n"
        digest = None
    if len(summary.encode()) > LIMIT // 2:
        raise PreviewError("The sanitized stack preview exceeds the PR comment size limit.")
    print(compact({
        "stack_id": stack["id"], "tree": tree,
        "status": "changes" if changes else "no-changes", "fingerprint": digest,
        "summary": summary, "delete": policy == "delete",
        "repository_risk": policy == "repository-risk",
    }))


def preview_header(repo, head, base, run_id, attempt):
    url = f"{os.environ['GITHUB_SERVER_URL']}/{repo}/actions/runs/{run_id}/attempts/{attempt}"
    return ["### OpenTofu stack preview", f"Head `{head}` · Base `{base}` · [Workflow run]({url})"]


def delete_opt_in(name, preview_id):
    return f"/opentofu-allow-delete {name} {preview_id}"


def repository_risk_opt_in(name, preview_id):
    return f"/opentofu-allow-repository-risk {name} {preview_id}"


def preview_section(name, status, summary, digest, preview_id, delete=False, repository_risk=False):
    sections = [f"#### {name} · {status.replace('-', ' ')}", summary.rstrip()]
    if status == "changes":
        sections.append(f"Preview ID `{preview_id}`" if digest else "Automatic comparison is unavailable for this plan.")
        if delete and digest:
            sections.extend([
                "To authorize these exact high-impact changes before merging, copy the following line into an approving "
                "review, or post it as a standalone comment on your own PR if you have repository write access.",
                f"```text\n{delete_opt_in(name, preview_id)}\n```",
            ])
        if repository_risk and digest:
            sections.extend([
                "The following line records exact opt-in for the displayed high-impact repository changes. "
                "Put it in your approving review, or post it by itself on your own PR if you have repository write access.",
                f"```text\n{repository_risk_opt_in(name, preview_id)}\n```",
            ])
    return sections


def test_merge_tree(repo, merge, base, head):
    commit = api(f"repos/{repo}/git/commits/{merge}")
    if [parent["sha"] for parent in commit["parents"]] != [base, head]:
        raise PreviewError("The test merge does not have the exact main and PR parents.")
    tree = commit["tree"]["sha"]
    if not re.fullmatch(SHA, tree):
        raise PreviewError("The test merge tree is invalid.")
    return tree


def test_merge_ready(repo, pull, base, head):
    """True when GitHub reports a test merge whose parents are exactly the main tip and the PR head."""
    merge = pull["merge_commit_sha"]
    if pull["mergeable"] is not True or not re.fullmatch(SHA, merge or ""):
        return False
    try:
        test_merge_tree(repo, merge, base, head)
    except PreviewError:
        # GitHub recomputes the test merge asynchronously, so it can briefly lag a new main tip.
        return False
    return True


def rejected_sections(rejected):
    sections = []
    for label, reason in rejected[:MAX_REJECTED]:
        sections.extend([f"#### {label} · rejected", reason])
    if len(rejected) > MAX_REJECTED:
        sections.append(f"{len(rejected) - MAX_REJECTED} more new registry entries were rejected and not planned.")
    return sections


def publish(directory):
    repo, number = recheck()
    previous = existing_comment(repo, number)
    run_id, run_attempt = (int(os.environ[name]) for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    head, base, merge = (os.environ[f"PREVIEW_{name}"] for name in ("HEAD", "BASE", "MERGE"))
    tree = test_merge_tree(repo, merge, base, head)
    evidence = {
        "version": 1, "head": head, "base": base, "merge": merge, "tree": tree,
        "run_id": run_id, "run_attempt": run_attempt, "stacks": {},
    }
    header_sections = preview_header(repo, head, base, run_id, run_attempt)
    stacks, rejected = preview_stacks(proposed_registry(repo, merge))
    if not stacks and not rejected:
        raise PreviewError("No OpenTofu stack is registered, so there is no preview to publish.")
    rejections = rejected_sections(rejected)
    reserved = 1500 + len("\n\n".join(rejections).encode())
    previews = {}
    for name, stack in stacks.items():
        path = Path(directory) / f"preview-{number}-{run_attempt}-{name}" / "preview.json"
        # download-artifact extracts a single match directly into the destination.
        flat = not path.is_file()
        if flat:
            path = Path(directory) / "preview.json"
        try:
            result = json.loads(path.read_text()) if path.is_file() else {}
        except (ValueError, OSError):
            result = {}
        if not isinstance(result, dict) or (flat and result.get("stack_id") != name):
            result = {}
        status, digest, summary = "failed", None, "Planning failed or did not finish. See the workflow run."
        if (
            result.get("tree") == tree and result.get("status") in {"changes", "no-changes"}
            and (result.get("fingerprint") is None or re.fullmatch(DIGEST, result["fingerprint"]))
            and isinstance(result.get("summary"), str) and len(result["summary"].encode()) <= LIMIT // 2
        ):
            status, digest, summary = (result[key] for key in ("status", "fingerprint", "summary"))
        previews[name] = (status, digest, summary, result.get("delete") is True, result.get("repository_risk") is True)

    def comment(stack_limit):
        sections = header_sections.copy()
        for name, (status, digest, summary, delete, repository_risk) in previews.items():
            if len(summary.encode()) > stack_limit and status != "failed":
                digest = None
                summary = "The sanitized result exceeds the available comment space. See the workflow artifact."

            preview_id = stack_preview_id(head, base, run_id, run_attempt, name, digest)
            evidence["stacks"][name] = {
                "status": status, "state_identity": stacks[name]["state_identity"],
                "fingerprint": digest, "preview_id": preview_id,
            }
            sections.extend(preview_section(
                name, status, summary, digest, preview_id, delete=delete, repository_risk=repository_risk,
            ))
        sections.extend(rejections)
        header = f"{MARKER}\n<!-- opentofu-evidence {compact(evidence)} -->\n\n"
        return header + "\n\n".join(sections)

    # Only divide space equally when the complete comment actually overflows.
    body = comment(LIMIT // 2)
    if len(body.encode()) > LIMIT:
        body = comment((LIMIT - reserved) // max(1, len(stacks)) - 700)
    if len(body.encode()) > LIMIT:
        raise PreviewError("The combined sanitized preview exceeds the PR comment size limit.")
    recheck()
    save_comment(repo, number, previous, body)


if __name__ == "__main__":
    try:
        command, *args = sys.argv[1:]
        {
            "select": select, "targets": targets, "recheck": recheck,
            "verify-merge": verify_merge, "render": stack_preview, "publish": publish,
        }[command](*args)
    except (PreviewError, RegistrationError) as error:
        sys.exit(str(error))
    except (KeyError, TypeError, ValueError, OSError, subprocess.CalledProcessError):
        sys.exit("OpenTofu preview failed. Inspect the workflow setup or configuration privately.")
