"""Pass only trusted workflow metadata, backend inputs and mapped credentials to the wrapper."""

import json
import os
from pathlib import Path
import sys


WORKFLOW = """
PATH HOME TMPDIR RUNNER_TEMP GITHUB_OUTPUT GITHUB_STEP_SUMMARY GITHUB_SHA GITHUB_REPOSITORY
GITHUB_RUN_ID GITHUB_RUN_ATTEMPT GITHUB_SERVER_URL GITHUB_REF GITHUB_EVENT_NAME
STACK_ID STACK_ROOT STATE_IDENTITY CREDENTIAL_PROFILE CREDENTIAL_SOURCE OPENTOFU_CLIENT_ROOT
OPENTOFU_CLIENT_CONFIG PREVIEW_HEAD PREVIEW_BASE PREVIEW_MERGE PR_NUMBER APPLY_DIR
PLAN_RUN_ID PLAN_ARTIFACT_ID OPERATION STACK_DIR R2_STATE_ENDPOINT R2_STATE_REGION B2_STATE_ENDPOINT B2_STATE_REGION
""".split()


def run(wrapper, *args):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from stacks import load_profiles

    try:
        variables = load_profiles()[os.environ["CREDENTIAL_PROFILE"]]["variables"]
    except (KeyError, ValueError, OSError):
        sys.exit("Invalid credential profile.")
    for source in variables.values():
        os.environ.pop(source, None)
    metadata = {key: os.environ[key] for key in WORKFLOW if key in os.environ}
    # Keep the mapping and workflow controls outside the Environment's reach.
    os.execvp("op", [
        "op", "run", "--environment", os.environ["OP_ENVIRONMENT_ID"], "--",
        sys.executable, "-I", "-S", str(Path(__file__).resolve()), "loaded",
        json.dumps(metadata), json.dumps(variables), wrapper, *args,
    ])


def loaded(metadata, mapping, wrapper, *args):
    env = json.loads(metadata)
    for destination, source in json.loads(mapping).items():
        if not os.environ.get(source):
            sys.exit("Missing mapped provider credential.")
        env[destination] = os.environ[source]
    backend = "B2" if env.get("B2_STATE_ENDPOINT") else "R2"
    for key in (f"{backend}_STATE_ACCESS_KEY_ID", f"{backend}_STATE_SECRET_ACCESS_KEY", "TOFU_STATE_PASSPHRASE"):
        if key in os.environ:
            env[key] = os.environ[key]
    os.execvpe("bash", ["bash", wrapper, "mapped", *args], env)


if __name__ == "__main__":
    if sys.argv[1] == "loaded":
        loaded(*sys.argv[2:])
    else:
        run(*sys.argv[1:])
