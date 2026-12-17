"""Run the reusable workflows locally for a client, through their published interface.

GitHub Actions can't run here, so the harness emulates what the platform's workflows rely on:

- A call is checked against the called workflow's `on.workflow_call`: every input and secret must be declared,
  required ones must be given, and the caller must grant every permission the called jobs ask for.
- `github.event` is the event payload the test writes to `event.json`, as in GitHub's `github` context.
- Jobs run in `needs` order with GitHub's default skip rule, matrices expand, and nested calls recurse.
- `run:` steps run for real, with the step's shell, env, outputs, GITHUB_ENV and step summary.
- A job's secrets are the ones passed to the call, except that an environment secret of the same name wins in a
  job that uses that environment. A job's vars are the repository's plus its environment's.
- The OIDC request variables exist only in jobs granted id-token: write. A stand-in endpoint issues a token whose
  job_workflow_ref and job_workflow_sha name the called workflow at the caller's pinned tag and PLATFORM_SHA.
- actions/checkout copies the client, or the proposed test merge, or this platform tree. A platform checkout
  must ask for exactly the repository and commit the token named.
- Upload and download of artifacts copy files. Installing OpenTofu or the 1Password CLI does nothing: the fake
  `op`, `gh` and `tofu` in `fakes/` stand in for them, so no step ever needs a real credential.
"""

import base64
from fnmatch import fnmatch
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading

from workflow_yaml import load


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
FAKES = Path(__file__).resolve().parent / "fakes"
PLATFORM_REPOSITORY = "rm-industries/opentofu-platform"
PLATFORM_SHA = "5ca1ab1e" * 5
LEVELS = {"none": 0, "read": 1, "write": 2}


class WorkflowError(AssertionError):
    pass


# Expressions: the subset the workflows use.

TOKEN = re.compile(
    r"\s*(?:(?P<string>'(?:[^']|'')*')|(?P<number>-?[0-9]+)|(?P<op>==|!=|&&|\|\||!|\(|\)|,)"
    r"|(?P<name>[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*)*))"
)
FUNCTIONS = {
    "fromJSON": json.loads,
    "toJSON": json.dumps,
    "cancelled": lambda: False,
    "always": lambda: True,
    "success": lambda: True,
    "failure": lambda: False,
}


def tokens(source):
    position, result = 0, []
    while position < len(source.rstrip()):
        match = TOKEN.match(source, position)
        if not match:
            raise WorkflowError(f"Unsupported expression: {source!r}")
        kind = match.lastgroup
        result.append((kind, match[kind]))
        position = match.end()
    return result


def truthy(value):
    return value not in ("", None, False, 0)


def text(value):
    if isinstance(value, bool):
        return str(value).lower()
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


class Expression:
    def __init__(self, source, context):
        self.items, self.index, self.context = tokens(source), 0, context

    def value(self):
        result = self.either()
        if self.index != len(self.items):
            raise WorkflowError(f"Unexpected {self.items[self.index]} in expression.")
        return result

    def peek(self):
        return self.items[self.index][1] if self.index < len(self.items) else None

    def take(self):
        self.index += 1
        return self.items[self.index - 1]

    def either(self):
        left = self.both()
        while self.peek() == "||":
            self.take()
            right = self.both()
            left = left if truthy(left) else right
        return left

    def both(self):
        left = self.negation()
        while self.peek() == "&&":
            self.take()
            right = self.negation()
            left = right if truthy(left) else left
        return left

    def negation(self):
        if self.peek() == "!":
            self.take()
            return not truthy(self.negation())
        return self.comparison()

    def comparison(self):
        left = self.primary()
        if self.peek() in ("==", "!="):
            operator = self.take()[1]
            right = self.primary()
            same = text(left).lower() == text(right).lower()
            return same if operator == "==" else not same
        return left

    def primary(self):
        kind, value = self.take()
        if value == "(":
            result = self.either()
            self.take()
            return result
        if kind == "string":
            return value[1:-1].replace("''", "'")
        if kind == "number":
            return int(value)
        if value in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[value]
        if self.peek() == "(":
            self.take()
            arguments = []
            while self.peek() != ")":
                arguments.append(self.either())
                if self.peek() == ",":
                    self.take()
            self.take()
            return FUNCTIONS[value](*arguments)
        result = self.context
        for part in value.split("."):
            result = result.get(part) if isinstance(result, dict) else None
        return result


def evaluate(source, context):
    return Expression(source, context).value()


def substitute(value, context):
    """Expand ${{ }} in a value. A value that is one whole expression keeps its type."""
    if isinstance(value, dict):
        return {key: substitute(item, context) for key, item in value.items()}
    if not isinstance(value, str):
        return value
    whole = re.fullmatch(r"\$\{\{(.*?)\}\}", value.strip(), flags=re.S)
    if whole and "${{" not in whole[1]:
        return evaluate(whole[1], context)
    return re.sub(r"\$\{\{(.*?)\}\}", lambda match: text(evaluate(match[1], context)), value)


def condition(source, context):
    source = str(source).strip()
    whole = re.fullmatch(r"\$\{\{(.*)\}\}", source, flags=re.S)
    return truthy(evaluate(whole[1] if whole else source, context))


# The stand-in OIDC endpoint.

class _TokenHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        harness = self.server.harness
        workflow = re.search(r"[?&]workflow=([^&]+)", self.path)[1]
        if self.headers.get("Authorization") != f"bearer request-{workflow}":
            self.send_response(401)
            self.end_headers()
            return
        claims = {
            "job_workflow_ref": f"{PLATFORM_REPOSITORY}/.github/workflows/{workflow}@refs/tags/{harness.tag}",
            "job_workflow_sha": PLATFORM_SHA,
            "repository": harness.github["repository"],
        }
        part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        body = json.dumps({"value": f"e30.{part}.signature"}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Harness:
    # The tag the example callers pin. A release bumps it with them, in the commit it tags.
    DEFAULT_TAG = "v0.7.0"

    def __init__(self, test, client, github, variables, environments, tag=DEFAULT_TAG):
        """`environments` maps each GitHub environment to its `vars` and `secrets`."""
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.client, self.github, self.variables, self.environments, self.tag = (
            Path(client), github, variables, environments, tag)
        self.proposed = None
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir()
        self.gh_responses = {}
        self.plans = {}
        self.jobs = []
        self.checkouts = []
        self.summary = []
        self.runs = 0
        self.server = HTTPServer(("127.0.0.1", 0), _TokenHandler)
        self.server.harness = self
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        test.addCleanup(self.server.server_close)
        test.addCleanup(self.server.shutdown)

    def github_context(self):
        event = self.root / "event.json"
        return {**self.github, "event": json.loads(event.read_text()) if event.exists() else {}}

    def log(self, name):
        path = self.root / f"{name}.log"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    # The published interface.

    def call(self, caller, job_id, inputs=None, secrets=None):
        """Run a client caller workflow's job, which calls a platform workflow at the pinned tag."""
        job = load(Path(caller).read_text())["jobs"][job_id]
        match = re.fullmatch(rf"{re.escape(PLATFORM_REPOSITORY)}/\.github/workflows/(opentofu-[a-z-]+\.yml)@(.+)",
                             job["uses"])
        if not match or match[2] != self.tag:
            raise WorkflowError(f"The caller must call the platform at {self.tag}: {job['uses']}")
        context = {"inputs": inputs or {}, "secrets": secrets or {}, "github": self.github_context(),
                   "vars": self.variables}
        return self.workflow(match[1], job, context)

    def required_permissions(self, name):
        required = {}
        for job in load((WORKFLOWS / name).read_text())["jobs"].values():
            nested = self.required_permissions(job["uses"].rsplit("/", 1)[1]) if "uses" in job else {}
            for scope, level in {**nested, **job.get("permissions", {})}.items():
                if LEVELS[level] > LEVELS[required.get(scope, "none")]:
                    required[scope] = level
        return required

    def workflow(self, name, caller_job, context):
        document = load((WORKFLOWS / name).read_text())
        interface = document["on"]["workflow_call"] or {}
        granted = caller_job.get("permissions", {})
        for scope, level in self.required_permissions(name).items():
            if LEVELS[granted.get(scope, "none")] < LEVELS[level]:
                raise WorkflowError(f"The call to {name} must grant {scope}: {level}.")
        inputs = {key: substitute(value, context) for key, value in caller_job.get("with", {}).items()}
        secrets = {key: substitute(value, context) for key, value in caller_job.get("secrets", {}).items()}
        for kind, given in (("inputs", inputs), ("secrets", secrets)):
            declared = interface.get(kind) or {}
            if set(given) - set(declared):
                raise WorkflowError(f"{name} does not declare {kind} {sorted(set(given) - set(declared))}.")
            for key, spec in declared.items():
                spec = spec or {}
                if key not in given and spec.get("required"):
                    raise WorkflowError(f"{name} requires the {kind[:-1]} {key}.")
                if kind == "inputs":
                    value = given.get(key, spec.get("default", False if spec.get("type") == "boolean" else ""))
                    if spec.get("type") == "boolean":
                        value = value is True or value == "true"
                    elif spec.get("type") == "number":
                        value = int(value)
                    given[key] = value
        results = self.run_workflow(name, document, inputs, secrets)
        outputs = {key: substitute(spec["value"], {"jobs": results})
                   for key, spec in (interface.get("outputs") or {}).items()}
        return outputs

    # Jobs.

    def run_workflow(self, name, document, inputs, secrets):
        results, pending = {}, dict(document["jobs"])
        while pending:
            ready = [job_id for job_id, job in pending.items() if all(need in results for need in needs(job))]
            if not ready:
                raise WorkflowError(f"{name}: unresolvable needs.")
            for job_id in ready:
                job = pending.pop(job_id)
                visible = {need: results[need] for need in needs(job)}
                results[job_id] = self.job(name, document, job_id, job, inputs, secrets, visible)
        return results

    def job(self, name, document, job_id, job, inputs, secrets, visible):
        context = {"inputs": inputs, "secrets": secrets, "github": self.github_context(), "vars": self.variables,
                   "needs": visible}
        explicit = "if" in job and re.search(r"\b(always|cancelled|failure|success)\(", str(job["if"]))
        if (
            (not explicit and any(result["result"] != "success" for result in visible.values()))
            or ("if" in job and not condition(job["if"], context))
        ):
            self.jobs.append((name, job_id, "skipped", None))
            return {"result": "skipped", "outputs": {}}
        strategy = job.get("strategy", {}).get("matrix")
        entries = substitute(strategy, context)["include"] if strategy else [None]
        outputs = {}
        for matrix in entries:
            context["matrix"] = matrix or {}
            if "uses" in job:
                outputs = self.workflow(job["uses"].rsplit("/", 1)[1], job, context)
            else:
                outputs = self.steps(name, document, job_id, job, context)
        return {"result": "success", "outputs": outputs}

    def steps(self, name, document, job_id, job, context):
        environment = substitute(job.get("environment"), context)
        scoped = self.environments.get(environment, {}) if environment else {}
        context = {**context, "vars": {**self.variables, **scoped.get("vars", {})},
                   "secrets": {**context["secrets"], **scoped.get("secrets", {})}, "steps": {}}
        self.runs += 1
        workspace = self.root / f"run-{self.runs}"
        runner_temp = self.root / f"temp-{self.runs}"
        workspace.mkdir()
        runner_temp.mkdir()
        context["runner"] = {"temp": str(runner_temp)}
        env = {}
        for scope in (document.get("env", {}), job.get("env", {})):
            env.update({key: text(substitute(value, context)) for key, value in scope.items()})
        context["env"] = env
        self.jobs.append((name, job_id, environment, dict(context.get("matrix") or {})))
        exported = {}
        for index, step in enumerate(job["steps"]):
            if "if" in step and not condition(step["if"], {**context, "env": {**env, **exported}}):
                continue
            outputs = {}
            if "uses" in step:
                outputs = self.action(step, context, workspace)
            else:
                outputs = self.run(name, job, step, context, {**env, **exported}, workspace, runner_temp, exported)
            if "id" in step:
                context["steps"][step["id"]] = {"outputs": outputs}
        return {key: text(substitute(value, context)) for key, value in job.get("outputs", {}).items()}

    def run(self, name, job, step, context, env, workspace, runner_temp, exported):
        files = {key: runner_temp / f"{key}-{self.runs}-{id(step)}" for key in ("output", "env", "script")}
        files["output"].touch()
        files["env"].touch()
        files["script"].write_text(step["run"])
        process_env = {
            "PATH": f"{FAKES}{os.pathsep}{os.environ['PATH']}", "HOME": os.environ.get("HOME", str(self.root)),
            "LANG": "C.UTF-8", "TMPDIR": str(runner_temp),
            "GITHUB_REPOSITORY": self.github["repository"], "GITHUB_REPOSITORY_ID": str(self.github["repository_id"]),
            **{"GITHUB_" + key.upper(): str(self.github[key])
               for key in ("actor", "actor_id", "triggering_actor") if key in self.github},
            "GITHUB_SHA": self.github["sha"], "GITHUB_REF": self.github["ref"],
            "GITHUB_EVENT_NAME": self.github["event_name"], "GITHUB_EVENT_PATH": str(self.root / "event.json"),
            "GITHUB_RUN_ID": str(self.github["run_id"]), "GITHUB_RUN_ATTEMPT": str(self.github["run_attempt"]),
            "GITHUB_SERVER_URL": "https://github.com", "GITHUB_WORKSPACE": str(workspace),
            "RUNNER_TEMP": str(runner_temp), "GITHUB_OUTPUT": str(files["output"]), "GITHUB_ENV": str(files["env"]),
            "GITHUB_STEP_SUMMARY": str(self.root / "summary.md"),
            "FAKE_LOGS": str(self.root), "FAKE_GH_RESPONSES": str(self.root / "gh.json"),
            "FAKE_TOFU_PLANS": str(self.root / "plans.json"),
            **{key: text(substitute(value, context)) for key, value in env.items()},
            **{key: text(substitute(value, context)) for key, value in step.get("env", {}).items()},
        }
        if job.get("permissions", {}).get("id-token") == "write":
            process_env["ACTIONS_ID_TOKEN_REQUEST_URL"] = (
                f"http://127.0.0.1:{self.server.server_port}/token?api-version=2.0&workflow={name}")
            process_env["ACTIONS_ID_TOKEN_REQUEST_TOKEN"] = f"request-{name}"
        (self.root / "gh.json").write_text(json.dumps(self.gh_responses))
        (self.root / "plans.json").write_text(json.dumps(self.plans))
        shell = step.get("shell", "bash")
        command = (["bash", "--noprofile", "--norc", "-eo", "pipefail", str(files["script"])] if shell == "bash"
                   else shell.replace("{0}", str(files["script"])).split())
        result = subprocess.run(command, cwd=workspace / step.get("working-directory", ""), env=process_env,
                                capture_output=True, text=True)
        if result.returncode:
            raise WorkflowError(f"{name} step {step.get('name', step['run'][:60])!r} failed:\n"
                                f"{result.stdout}\n{result.stderr}")
        for line in files["env"].read_text().splitlines():
            key, value = line.split("=", 1)
            exported[key] = value
        return dict(line.split("=", 1) for line in files["output"].read_text().splitlines() if "=" in line)

    def action(self, step, context, workspace):
        action = step["uses"].split("@", 1)[0]
        settings = substitute(step.get("with", {}), context)
        if action == "actions/checkout":
            self.checkout(settings, workspace)
        elif action == "actions/upload-artifact":
            source = Path(settings["path"])
            destination = self.artifacts / settings["name"]
            if destination.exists():
                raise WorkflowError(f"Artifact {settings['name']} uploaded twice.")
            if source.is_dir():
                shutil.copytree(source, destination)
            else:
                destination.mkdir()
                shutil.copy(source, destination / source.name)
            return {"artifact-id": str(len(list(self.artifacts.iterdir())) + 900)}
        elif action == "actions/download-artifact":
            matches = sorted(path for path in self.artifacts.iterdir() if fnmatch(path.name, settings["pattern"]))
            target = Path(settings["path"])
            for match in matches:
                # A single match extracts directly into the destination, as download-artifact does.
                shutil.copytree(match, target if len(matches) == 1 or settings.get("merge-multiple") else target / match.name, dirs_exist_ok=True)
        elif action not in ("opentofu/setup-opentofu", "1Password/install-cli-action"):
            raise WorkflowError(f"The harness does not emulate {action}.")
        return {}

    def checkout(self, settings, workspace):
        repository = settings.get("repository") or self.github["repository"]
        destination = workspace / settings.get("path", "")
        self.checkouts.append((repository, settings.get("ref"), settings.get("path", "")))
        if repository == PLATFORM_REPOSITORY:
            if settings.get("ref") != PLATFORM_SHA:
                raise WorkflowError(f"The platform checkout asked for {settings.get('ref')!r}, not the called commit.")
            for folder in (".github/ci", "scripts"):
                shutil.copytree(ROOT / folder, destination / folder,
                                ignore=shutil.ignore_patterns("__pycache__"))
        elif repository != self.github["repository"]:
            raise WorkflowError(f"Unexpected checkout of {repository}.")
        elif settings.get("ref") in (None, ""):
            shutil.copytree(self.client, destination, dirs_exist_ok=True)
        elif self.proposed and settings["ref"] == self.proposed[1]:
            subprocess.run(["git", "clone", "--quiet", str(self.proposed[0]), str(destination)], check=True)
            subprocess.run(["git", "-C", str(destination), "checkout", "--quiet", settings["ref"]], check=True)
        else:
            raise WorkflowError(f"Unexpected client ref {settings['ref']!r}.")


def needs(job):
    value = job.get("needs", [])
    return [value] if isinstance(value, str) else value
