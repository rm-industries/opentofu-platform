"""Pass only trusted workflow metadata, backend inputs and mapped credentials to the wrapper."""

import json
import os
from pathlib import Path
import subprocess
import sys
import threading


WORKFLOW = """
PATH HOME TMPDIR RUNNER_TEMP GITHUB_OUTPUT GITHUB_STEP_SUMMARY GITHUB_SHA GITHUB_REPOSITORY
GITHUB_RUN_ID GITHUB_RUN_ATTEMPT GITHUB_SERVER_URL GITHUB_REF GITHUB_EVENT_NAME
STACK_ID STACK_ROOT STATE_IDENTITY CREDENTIAL_PROFILE CREDENTIAL_SOURCE OPENTOFU_CLIENT_ROOT
OPENTOFU_CLIENT_CONFIG PREVIEW_HEAD PREVIEW_BASE PREVIEW_MERGE PR_NUMBER APPLY_DIR
PLAN_RUN_ID PLAN_ARTIFACT_ID OPERATION STACK_DIR R2_STATE_ENDPOINT R2_STATE_REGION B2_STATE_ENDPOINT B2_STATE_REGION
""".split()


def github_values():
    try:
        values = json.loads(os.environ.pop("OPENTOFU_CREDENTIALS", ""))
        if not isinstance(values, dict):
            raise ValueError
        for value in values.values():
            if not isinstance(value, str) or "\0" in value:
                raise ValueError
            value.encode("utf-8")  # Reject unpaired surrogates before exec.
        return values
    except (ValueError, RecursionError):
        pass
    sys.exit("Missing or invalid OPENTOFU_CREDENTIALS.")


def onepassword(*command):
    # Limit only startup. Keep op running to mask the command's output.
    timeout = os.environ.get("OP_LOAD_TIMEOUT", "45")
    if not timeout.isascii() or not timeout.isdigit() or not 1 <= len(timeout) <= 4 or int(timeout) == 0:
        sys.exit("Invalid 1Password startup timeout.")
    with subprocess.Popen(["op", "run", "--environment", os.environ["OP_ENVIRONMENT_ID"], "--",
                           sys.executable, "-I", "-S", str(Path(__file__).resolve()), "loaded", *command],
                          stderr=subprocess.PIPE) as process:
        timer = threading.Timer(int(timeout), process.kill)
        timer.start()
        try:
            for line in process.stderr:
                if line == b"opentofu-credentials-loaded\n":
                    break
            else:
                sys.exit("1Password failed or timed out. Check access to the configured Environment.")
        finally:
            timer.cancel()
        for line in process.stderr:
            sys.stderr.buffer.write(line)
        sys.exit(process.wait())


def trusted_metadata(settings):
    metadata = {key: os.environ[key] for key in WORKFLOW if key in os.environ}
    if "state_passphrase_alias" in settings:
        metadata["STATE_PASSPHRASE_ALIAS"] = settings["state_passphrase_alias"]
    for key in settings.get("inputs", []):
        if not os.environ.get(key):
            sys.exit(f"Missing required profile input: {key}")
        metadata[key] = os.environ[key]
    return metadata


def credential_mapping(profiles, profile, stack):
    settings = profiles[profile]
    roots = {os.environ[key] for key in ("STACK_ROOT", "STACK_DIR") if key in os.environ}
    if "allowed_stacks" in settings:
        binding = settings["allowed_stacks"].get(stack)
        if (not binding or roots != {binding["root"]}
                or os.environ.get("STATE_IDENTITY") != binding["state_identity"]):
            sys.exit("Invalid credential profile stack binding.")
    repository = profiles["github-repositories"]
    selected = repository.get("repository_stack")
    if stack != (selected["id"] if selected else "github-repositories"):
        return settings.get("variables")
    if selected:
        if profile != selected["credential_profile"] or roots != {selected["root"]}:
            sys.exit("Invalid repository stack credentials.")
    if "repository_variables" in settings:
        app = ("GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_PRIVATE_KEY_PEM")
        return {**settings["repository_variables"], **{key: key for key in app}}
    return settings.get("variables")


def repository_keys(profiles):
    # A shared Environment can supply repository secrets to other built-ins.
    bindings = profiles["github-repositories"].get("repository_variables", {})
    return (*bindings, *bindings.values())


def preset_command(profiles, *command):
    keys = repository_keys(profiles)
    if not keys:
        return command
    return ("env", *(arg for key in keys for arg in ("-u", key)), *command)


def run(wrapper, *args):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from stacks import load_profiles

    profile = os.environ.get("CREDENTIAL_PROFILE")
    github = os.environ["CREDENTIAL_SOURCE"] == "github-environment"
    try:
        profiles = load_profiles()
        settings = profiles[profile]
        variables = credential_mapping(profiles, profile, os.environ["STACK_ID"])
    except (KeyError, ValueError, OSError):
        sys.exit("Invalid credential profile.")
    if variables is None:
        if not github:
            onepassword("preset", *preset_command(profiles, "bash", wrapper, "loaded", *args))
        for key in repository_keys(profiles):
            os.environ.pop(key, None)
        values = github_values()
        keys = ["CLOUDFLARE_API_TOKEN", "GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID",
                "GITHUB_APP_PRIVATE_KEY_PEM"]
        execute(os.environ, {}, values, wrapper, args, keys)
    for source in variables.values():
        os.environ.pop(source, None)
    metadata = trusted_metadata(settings)
    if github:
        execute(metadata, variables, github_values(), wrapper, args)
    onepassword(json.dumps(metadata), json.dumps(variables), wrapper, *args)


def local(profile, stack, environment, ready, *command):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from stacks import load_profiles

    profiles = load_profiles()
    settings = profiles[profile]
    mapping = credential_mapping(profiles, profile, stack)
    command = (*command, "mapped" if mapping is not None else "loaded")
    if mapping is not None:
        for source in mapping.values():
            os.environ.pop(source, None)
        metadata = trusted_metadata(settings)
        metadata["LOCAL_PLAN_STAGE"] = os.environ["LOCAL_PLAN_STAGE"]
        command = (sys.executable, "-I", "-S", str(Path(__file__).resolve()), "local-loaded", ready,
                   json.dumps(metadata), json.dumps(mapping), *command)
    else:
        command = preset_command(profiles, *command)
    os.execvp("op", ["op", "run", "--environment", environment, "--", *command])


def mapped_environment(env, mapping, values, preset_keys=()):
    for destination, source in mapping.items():
        if not values.get(source):
            sys.exit("Missing mapped provider credential.")
        env[destination] = values[source]
    backend = "B2" if env.get("B2_STATE_ENDPOINT") else "R2"
    state = (f"{backend}_STATE_ACCESS_KEY_ID", f"{backend}_STATE_SECRET_ACCESS_KEY", "TOFU_STATE_PASSPHRASE")
    for key in (*preset_keys, *state):
        if key in values:
            env[key] = values[key]
    return env


def execute(env, mapping, values, wrapper, args, preset_keys=()):
    env = mapped_environment(env, mapping, values, preset_keys)
    os.execvpe("bash", ["bash", wrapper, "loaded" if preset_keys else "mapped", *args], env)


if __name__ == "__main__":
    if sys.argv[1] == "local":
        local(*sys.argv[2:])
    elif sys.argv[1] == "local-loaded":
        Path(sys.argv[2]).touch()
        env = mapped_environment(json.loads(sys.argv[3]), json.loads(sys.argv[4]), os.environ)
        os.execvpe(sys.argv[5], sys.argv[5:], env)
    elif sys.argv[1] == "loaded":
        print("opentofu-credentials-loaded", file=sys.stderr, flush=True)
        if sys.argv[2] == "preset":
            os.execvp(sys.argv[3], sys.argv[3:])
        execute(json.loads(sys.argv[2]), json.loads(sys.argv[3]), os.environ, sys.argv[4], sys.argv[5:])
    else:
        run(*sys.argv[1:])
