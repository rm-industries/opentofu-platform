"""Non-interactive helpers for scripts/bootstrap/wizard.sh.

Every name (the organization, vault, Environments, items and Apps) comes from
the client manifest, passed as --manifest PATH or BOOTSTRAP_MANIFEST and read
through scripts/client_manifest.py, which holds the naming defaults.

Every subcommand keeps secrets off argv, off stdout and off disk: secrets
arrive on stdin and leave only through stdin pipes to `op`.
"""

import argparse
import datetime
import hashlib
import hmac
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), os.pardir))
import client_manifest  # noqa: E402

MANIFEST_ENV = "BOOTSTRAP_MANIFEST"


class HelperError(Exception):
    pass


_client = None


def client():
    """The resolved client manifest, loaded once. It must pass the schema and the naming check."""
    global _client
    if _client is None:
        path = os.environ.get(MANIFEST_ENV)
        if not path:
            raise HelperError(f"Pass --manifest PATH or set {MANIFEST_ENV} to the client manifest.")
        try:
            resolved = client_manifest.load(path)
        except client_manifest.ManifestError as error:
            raise HelperError(str(error))
        violations = client_manifest.check_names(resolved)
        if violations:
            raise HelperError("The client manifest breaks the naming conventions:\n"
                              + "\n".join(f"  - {violation}" for violation in violations))
        _client = resolved
    return _client


def organization():
    return client()["organization"]


def repository_url():
    return f"https://github.com/{client_manifest.repository(client())}"


def manifest_value(key):
    """A scalar from the resolved manifest; an unset optional value is empty."""
    try:
        value = client_manifest.get(client(), key)
    except client_manifest.ManifestError as error:
        raise HelperError(str(error))
    if isinstance(value, (dict, list)):
        raise HelperError(f"{key} is not a single value.")
    if value is None:
        return ""
    return json.dumps(value) if isinstance(value, bool) else str(value)


def item_title(key):
    return client_manifest.item_title(client(), key)


def item_category(key):
    return client_manifest.item_category(client(), key)


class Role:
    """Everything derived from a CI role. The wizard reads these through `helper.py role`.

    The names come from the client manifest; the rest is fixed by the platform."""

    def __init__(self, name, level, cloudflare_item, other, github_environment):
        self.name = name
        self.title = client_manifest.ROLE_TITLES[name]
        self.upper = name.upper()
        self.permission_level = level
        self.cloudflare_item = cloudflare_item
        self.other = other
        self.github_environment = github_environment

    @property
    def app_name(self):
        return client_manifest.app_name(client(), self.name)

    @property
    def op_environment_name(self):
        return client_manifest.environment(client(), self.name)

    @property
    def service_account(self):
        return client_manifest.service_account(client(), self.name)


ROLES = {
    "plan": Role("plan", "read", "cloudflare-read", "deploy", "tofu-plan"),
    "deploy": Role("deploy", "write", "cloudflare-write", "plan", "tofu-apply"),
}
assert tuple(ROLES) == client_manifest.ROLES
ROLE_FIELDS = ("title", "upper", "app_name", "other", "github_environment", "op_environment_name", "service_account")

# Repository and organization permissions both Apps hold: read for Plan,
# write for Deploy.
SHARED_PERMISSIONS = (
    "administration",
    "actions",
    "actions_variables",
    "secrets",
    "environments",
    "repository_hooks",
    "issues",
    "pages",
    "repository_custom_properties",
    "organization_administration",
    "members",
    "organization_actions_variables",
    "organization_secrets",
    "organization_hooks",
    "organization_custom_roles",
)


def app_permissions(role):
    level = ROLES[role].permission_level
    permissions = {key: level for key in SHARED_PERMISSIONS}
    # The pinned GitHub provider needs Contents write to read merge settings.
    permissions["contents"] = "write"
    permissions["metadata"] = "read"
    if role == "deploy":
        # GitHub offers Workflows only as write, so the Plan App goes without.
        permissions["workflows"] = "write"
    return permissions


def app_manifest(role):
    if role not in ROLES:
        raise HelperError(f"Unknown role: {role}")
    url = repository_url()
    return {
        "name": ROLES[role].app_name,
        "url": url,
        "description": f"OpenTofu {role} identity for {organization()}.",
        "public": False,
        "hook_attributes": {"url": url, "active": False},
        "redirect_url": url,
        "default_events": [],
        "default_permissions": app_permissions(role),
    }


def creation_url(state):
    return f"https://github.com/organizations/{organization()}/settings/apps/new?state={state}"


def manifest_form(role, state):
    manifest = html.escape(json.dumps(app_manifest(role)), quote=True)
    action = html.escape(creation_url(state), quote=True)
    title = html.escape(ROLES[role].app_name)
    return f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Create {title}</title></head>
<body>
<form id="manifest-form" action="{action}" method="post">
<input type="hidden" name="manifest" value="{manifest}">
<p>Creating the GitHub App <strong>{title}</strong> for {html.escape(organization())}.</p>
<button type="submit">Continue to GitHub</button>
</form>
<script>document.getElementById("manifest-form").submit();</script>
</body>
</html>
"""


def vault_item(key, fields):
    """Build the 1Password item for a canonical key, with the manifest's title and category.

    Fields are (label, value, concealed) tuples."""
    return {
        "title": item_title(key),
        "category": item_category(key),
        "fields": [
            {"id": label, "label": label, "type": "CONCEALED" if concealed else "STRING", "value": value}
            for label, value, concealed in fields
        ],
    }


def redact(text, secrets):
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


def op_create_item(vault_id, item, secrets):
    """Create an item from stdin; op's output is discarded because it echoes fields."""
    result = subprocess.run(
        ["op", "item", "create", "--vault", vault_id, "-", "--format", "json"],
        input=json.dumps(item),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode:
        raise HelperError("op item create failed: " + redact(result.stderr.strip(), secrets))


def manifest_code(redirect, expected_state):
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(redirect.strip()).query)
    states = query.get("state", [])
    codes = query.get("code", [])
    if states != [expected_state]:
        raise HelperError("The pasted URL is not from this wizard's manifest form (state mismatch).")
    if len(codes) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]+", codes[0]):
        raise HelperError("The pasted URL has no manifest code.")
    return codes[0]


def exchange_manifest_code(code):
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    request = urllib.request.Request(
        f"{api}/app-manifests/{code}/conversions",
        data=b"",
        method="POST",
        headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.URLError as error:
        if not isinstance(error, urllib.error.HTTPError):
            raise HelperError("Couldn't reach the GitHub API to exchange the manifest code.")
        raise HelperError(
            f"GitHub rejected the manifest code (HTTP {error.code}). Codes are single-use and "
            "expire after one hour: delete the half-created App and start this step again."
        )


def convert_app(role, state, vault_id, redirect):
    code = manifest_code(redirect, state)
    app = exchange_manifest_code(code)
    secrets = [app.get("pem"), app.get("client_secret"), app.get("webhook_secret"), code]
    item = vault_item(
        f"{role}-app",
        [
            ("app_id", str(app["id"]), False),
            ("slug", app["slug"], False),
            ("client_id", app.get("client_id", ""), False),
            ("private_key", app["pem"], True),
            ("client_secret", app.get("client_secret", ""), True),
            ("webhook_secret", app.get("webhook_secret") or "", True),
        ],
    )
    # Store first: the private key is only returned once.
    op_create_item(vault_id, item, secrets)
    problems = []
    owner = app.get("owner") or {}
    if owner.get("login") != organization() or owner.get("type") != "Organization":
        problems.append(f"The App is owned by {owner.get('login')!r}, not the {organization()} organization.")
    if app.get("name") != ROLES[role].app_name:
        problems.append(f"The App is named {app.get('name')!r}, not {ROLES[role].app_name!r}.")
    expected = app_permissions(role)
    granted = app.get("permissions") or {}
    for key in sorted(set(expected) | set(granted)):
        if expected.get(key) != granted.get(key):
            problems.append(f"Permission {key}: expected {expected.get(key)}, got {granted.get(key)}.")
    print(app["id"], app["slug"])
    if problems:
        raise HelperError("\n".join(problems))


STAGES = (
    "R2 state bucket and token",
    "Cloudflare read and write tokens",
    "GitHub Apps",
    "1Password vault",
    "1Password Environments and service accounts",
    "GitHub environments",
)

_HEX32 = r"[0-9a-f]{32}"
_OP_ID = r"[a-z0-9]{26}"
_NUMBER = r"[0-9]{1,12}"
_SLUG = r"[a-z0-9][a-z0-9-]{0,63}"

# The wizard's state file holds only these non-secret identifiers. Each
# format is narrow enough that a pasted token or key is rejected.
STATE_KEYS = {
    "CLOUDFLARE_ACCOUNT_ID": _HEX32,
    "CLOUDFLARE_ZONE_ID": _HEX32,
    "R2_STATE_ENDPOINT": rf"https://{_HEX32}(\.eu|\.fedramp)?\.r2\.cloudflarestorage\.com",
    "R2_STATE_REGION": r"auto",
    "VAULT_ID": _OP_ID,
    "PLAN_APP_ID": _NUMBER,
    "PLAN_APP_SLUG": _SLUG,
    "PLAN_INSTALLATION_ID": _NUMBER,
    "DEPLOY_APP_ID": _NUMBER,
    "DEPLOY_APP_SLUG": _SLUG,
    "DEPLOY_INSTALLATION_ID": _NUMBER,
    "PLAN_OP_ENVIRONMENT_ID": _OP_ID,
    "DEPLOY_OP_ENVIRONMENT_ID": _OP_ID,
}
STATE_KEYS.update({f"STAGE_{number}_DONE": "1" for number in range(1, len(STAGES) + 1)})


def read_state(path):
    values = {}
    try:
        with open(path, encoding="utf-8") as state:
            for line in state:
                match = re.fullmatch(r"([A-Z0-9_]+)='([^']*)'\n?", line)
                if match:
                    values[match.group(1)] = match.group(2)
    except FileNotFoundError:
        pass
    return values


def write_state(path, key, value):
    pattern = STATE_KEYS.get(key)
    if pattern is None:
        raise HelperError(f"{key} is not a wizard state key; secrets never go in the state file.")
    if not re.fullmatch(pattern, value):
        raise HelperError(f"The value for {key} doesn't look like a {key}; nothing was saved.")
    values = read_state(path)
    values[key] = value
    # mkstemp creates a fresh, unpredictable name with O_EXCL at mode 0600, so a
    # planted file or link is never written through; rename then swaps it in.
    directory = os.path.dirname(os.path.abspath(path))
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=".wizard-state.")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as state:
            state.writelines(f"{name}='{values[name]}'\n" for name in sorted(values))
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def stage_number(text):
    if not re.fullmatch(r"[0-9]+", text) or not 1 <= int(text) <= len(STAGES):
        raise HelperError(f"Unknown stage {text}; stages are 1 to {len(STAGES)}.")
    return int(text)


def stages_to_run(path, start=None):
    numbers = range(1, len(STAGES) + 1)
    if start is not None:
        return [number for number in numbers if number >= stage_number(start)]
    done = read_state(path)
    return [number for number in numbers if done.get(f"STAGE_{number}_DONE") != "1"]


def state_command(args):
    if args.action == "get":
        value = read_state(args.file).get(args.key)
        if value is None:
            sys.exit(1)
        sys.stdout.write(value)
    elif args.action == "set":
        write_state(args.file, args.key, args.value)
    elif args.action == "done":
        write_state(args.file, f"STAGE_{stage_number(args.stage)}_DONE", "1")
    elif args.action == "plan":
        print(" ".join(str(number) for number in stages_to_run(args.file, args.start)))
    elif args.action == "status":
        values = read_state(args.file)
        for number, name in enumerate(STAGES, 1):
            status = "done" if values.get(f"STAGE_{number}_DONE") == "1" else "pending"
            print(f"{number}. {status:<8} {name}")


# Canonical items in the vault, by key, with the fields `store-item` files from
# NUL-separated stdin. The App items come from `convert-app` and the passphrase
# is generated by `op` itself. Their titles come from the client manifest.
ITEM_FIELDS = {
    "r2-state": ("access key", "secret access key"),
    "cloudflare-read": ("credential",),
    "cloudflare-write": ("credential",),
    "plan-app": None,
    "deploy-app": None,
    "passphrase": None,
    "plan-service-account": ("credential",),
    "deploy-service-account": ("credential",),
}
assert set(ITEM_FIELDS) == set(client_manifest.ITEM_KEYS)


def environment_mapping(role):
    """Variable name -> (item key, field) for a role's 1Password Environment."""
    app = f"{role}-app"
    return {
        "CLOUDFLARE_API_TOKEN": (ROLES[role].cloudflare_item, "credential"),
        "GITHUB_APP_ID": (app, "app_id"),
        "GITHUB_APP_INSTALLATION_ID": (app, "installation_id"),
        "GITHUB_APP_PRIVATE_KEY_PEM": (app, "private_key"),
        "R2_STATE_ACCESS_KEY_ID": ("r2-state", ITEM_FIELDS["r2-state"][0]),
        "R2_STATE_SECRET_ACCESS_KEY": ("r2-state", ITEM_FIELDS["r2-state"][1]),
        "TOFU_STATE_PASSPHRASE": ("passphrase", "password"),
    }


def role_specific_references(role):
    """The (item key, field) pairs only this role may hold: its Cloudflare token and App key and ID."""
    app = f"{role}-app"
    return [(ROLES[role].cloudflare_item, "credential"), (app, "private_key"), (app, "app_id")]


def run_op(args, stdin=None, secrets=(), env=None, capture=False):
    result = subprocess.run(
        ["op", *args],
        input=stdin,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    if result.returncode:
        raise HelperError(f"op {' '.join(args[:3])} failed: " + redact(result.stderr.strip(), secrets))
    return result.stdout if capture else None


def item_ids(vault_id):
    listing = json.loads(run_op(["item", "list", "--vault", vault_id, "--format", "json"], capture=True) or "[]")
    ids = {}
    for item in listing:
        ids.setdefault(item.get("title"), []).append(item.get("id"))
    return ids


def find_item(vault_id, key, ids=None):
    title = item_title(key)
    matches = (ids if ids is not None else item_ids(vault_id)).get(title, [])
    if len(matches) != 1:
        problem = "is missing from" if not matches else "appears more than once in"
        raise HelperError(f"The item {title!r} {problem} the vault.")
    return matches[0]


def op_read(vault_id, item_id, field):
    return run_op(["read", "--no-newline", f"op://{vault_id}/{item_id}/{field}"], capture=True)


def store_item(key, vault_id, values):
    title, fields = item_title(key), ITEM_FIELDS[key]
    if not fields or len(values) != len(fields) or not all(values):
        raise HelperError(f"Expected {len(fields or ())} non-empty value(s) for {title!r}.")
    item = vault_item(key, [(field, value, True) for field, value in zip(fields, values)])
    op_create_item(vault_id, item, values)


def env_sync(role, vault_id, environment_id):
    ids = item_ids(vault_id)
    mapping = environment_mapping(role)
    # Resolve every item before writing anything.
    references = {name: (find_item(vault_id, key, ids), field) for name, (key, field) in mapping.items()}
    listing = json.loads(
        run_op(["environment", "secret", "list", environment_id, "--format", "json"], capture=True) or "[]"
    )
    existing = {entry.get("name") for entry in listing}
    for name, (item_id, field) in sorted(references.items()):
        value = op_read(vault_id, item_id, field)
        verb = "edit" if name in existing else "create"
        run_op(
            ["environment", "secret", verb, name, "-", "--environment", environment_id],
            stdin=json.dumps({"value": value, "concealed": True}),
            secrets=[value],
        )
        print(f"  {name}: {'updated' if verb == 'edit' else 'added'}")


def sha256(value):
    return hashlib.sha256(value.encode()).hexdigest()


def check_env(role, app_id, forbidden):
    problems = []
    names = sorted(environment_mapping(role))
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        problems.append("Missing from the Environment: " + ", ".join(missing))
    if os.environ.get("GITHUB_APP_ID") and os.environ["GITHUB_APP_ID"] != app_id:
        problems.append(f"GITHUB_APP_ID is not the {ROLES[role].app_name} App.")
    pem = os.environ.get("GITHUB_APP_PRIVATE_KEY_PEM")
    if pem and not re.fullmatch(
        r"\s*-----BEGIN (RSA PRIVATE KEY|PRIVATE KEY)-----[A-Za-z0-9+/=\s]+-----END \1-----\s*", pem
    ):
        problems.append("GITHUB_APP_PRIVATE_KEY_PEM is not a PEM private key.")
    # Scan every value in the process, so a credential `op run` injects under any name is caught.
    for name, value in sorted(os.environ.items()):
        if value and sha256(value) in forbidden:
            problems.append(f"{name} holds a {ROLES[role].other} credential.")
    if problems:
        raise HelperError("\n".join(problems))
    for name in names:
        print(f"  {name}: present")


def verify_environment(role, vault_id, environment_id, other_environment_id, app_id):
    """Prove the role's service account loads its Environment and nothing else."""
    ids = item_ids(vault_id)
    token = op_read(vault_id, find_item(vault_id, f"{role}-service-account", ids), "credential")
    forbidden = [
        sha256(op_read(vault_id, find_item(vault_id, key, ids), field))
        for key, field in role_specific_references(ROLES[role].other)
    ]
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in environment_mapping(role) and not name.startswith("OP_")
    }
    env["OP_SERVICE_ACCOUNT_TOKEN"] = token
    check = [sys.executable, os.path.abspath(__file__), "check-env", role, "--app-id", app_id]
    for digest in forbidden:
        check += ["--forbid-sha256", digest]
    result = subprocess.run(
        ["op", "run", "--environment", environment_id, "--", *check],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env,
    )
    sys.stdout.write(redact(result.stdout, [token]))
    if result.returncode:
        raise HelperError(
            "The service account could not load a valid Environment:\n" + redact(result.stderr.strip(), [token])
        )
    vaults = subprocess.run(
        ["op", "vault", "list", "--format", "json"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env,
    )
    if vaults.returncode == 0 and json.loads(vaults.stdout or "[]"):
        raise HelperError("The service account can read vaults; it must only read its Environment.")
    print("  no vault access: confirmed")
    other = subprocess.run(
        ["op", "run", "--environment", other_environment_id, "--", "true"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
    )
    if other.returncode == 0:
        raise HelperError(f"The service account can also load the {ROLES[role].other} Environment.")
    print(f"  {ROLES[role].other} Environment: not readable")


def cloudflare_get(path, token):
    base = os.environ.get("CLOUDFLARE_API_BASE", "https://api.cloudflare.com/client/v4").rstrip("/")
    request = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.URLError as error:
        if not isinstance(error, urllib.error.HTTPError):
            raise HelperError("Couldn't reach the Cloudflare API.")
        raise HelperError(f"Cloudflare answered HTTP {error.code} for {path.split('?')[0]}.")


def cloudflare_verify(account_id, token):
    try:
        status = cloudflare_get(f"/accounts/{account_id}/tokens/verify", token)["result"]["status"]
    except HelperError:
        status = cloudflare_get("/user/tokens/verify", token)["result"]["status"]
    if status != "active":
        raise HelperError(f"The token is {status}, not active.")
    print("  token: active")


def cloudflare_zone_id(zone, token):
    zones = cloudflare_get(f"/zones?name={urllib.parse.quote(zone)}", token)["result"]
    if len(zones) != 1:
        raise HelperError(f"The read token can't see the {zone} zone.")
    print(zones[0]["id"])


def cloudflare_bucket_check(account_id, bucket, token):
    cloudflare_get(f"/accounts/{account_id}/r2/buckets/{bucket}", token)
    rules = cloudflare_get(f"/accounts/{account_id}/r2/buckets/{bucket}/lifecycle", token)["result"].get("rules") or []
    deleting = [rule.get("id", "?") for rule in rules if rule.get("enabled", True) and rule.get("deleteObjectsTransition")]
    if deleting:
        raise HelperError(f"Lifecycle rules delete objects in {bucket}: {', '.join(deleting)}. Remove them.")
    print(f"  {bucket}: exists, no object-deleting lifecycle rules")


def r2_check(endpoint, bucket, access_key_id, secret_access_key):
    """List one object with a SigV4-signed request to prove the token reaches the bucket."""
    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date = now.strftime("%Y%m%d")
    host = urllib.parse.urlsplit(endpoint).netloc
    query = "list-type=2&max-keys=1"
    payload = hashlib.sha256(b"").hexdigest()
    headers = f"host:{host}\nx-amz-content-sha256:{payload}\nx-amz-date:{amz_date}\n"
    signed = "host;x-amz-content-sha256;x-amz-date"
    canonical = "\n".join(["GET", f"/{bucket}", query, headers, signed, payload])
    scope = f"{date}/auto/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    key = ("AWS4" + secret_access_key).encode()
    for part in (date, "auto", "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    request = urllib.request.Request(
        f"{endpoint.rstrip('/')}/{bucket}?{query}",
        headers={
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload,
            "Authorization": f"AWS4-HMAC-SHA256 Credential={access_key_id}/{scope}, "
            f"SignedHeaders={signed}, Signature={signature}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30):
            pass
    except urllib.error.URLError as error:
        if not isinstance(error, urllib.error.HTTPError):
            raise HelperError(f"Couldn't reach {endpoint}.")
        raise HelperError(f"R2 answered HTTP {error.code}: check the token is scoped to {bucket}.")
    print(f"  {bucket}: the state token can list it")


def stdin_values():
    return [value for value in sys.stdin.read().split("\0") if value != ""]


def pick_id(text, name):
    """The ID of the one entry in a JSON listing with this name, or "" when absent or repeated."""
    matches = [entry.get("id") for entry in (json.loads(text) if text.strip() else []) if entry.get("name") == name]
    return matches[0] if len(matches) == 1 else ""


def stdin_token():
    return sys.stdin.read().strip()


def r2_check_command(args):
    values = stdin_values()
    if len(values) != 2:
        raise HelperError("Expected the R2 access key ID and secret on stdin.")
    r2_check(args.endpoint, args.bucket, *values)


def manifest_form_command(args):
    with open(args.output, "w", encoding="utf-8") as output:
        output.write(manifest_form(args.role, args.state))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", help=f"The client manifest; defaults to ${MANIFEST_ENV}.")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name, func, help=None):
        command = commands.add_parser(name, help=help)
        command.set_defaults(func=func)
        return command

    command = add("manifest", lambda a: print(json.dumps(app_manifest(a.role), indent=2)),
                  "Print an App manifest as JSON.")
    command.add_argument("role", choices=sorted(ROLES))

    command = add("manifest-form", manifest_form_command, "Write a self-submitting manifest form.")
    command.add_argument("role", choices=sorted(ROLES))
    command.add_argument("--state", required=True)
    command.add_argument("--output", required=True)

    command = add("convert-app", lambda a: convert_app(a.role, a.state, a.vault_id, sys.stdin.read()),
                  "Exchange the manifest redirect URL (stdin) and store the App in 1Password.")
    command.add_argument("role", choices=sorted(ROLES))
    command.add_argument("--state", required=True)
    command.add_argument("--vault-id", required=True)

    command = add("state", state_command, "Read or update the wizard's non-secret state file.")
    command.add_argument("--file", required=True)
    actions = command.add_subparsers(dest="action", required=True)
    action = actions.add_parser("get")
    action.add_argument("key")
    action = actions.add_parser("set")
    action.add_argument("key")
    action.add_argument("value")
    action = actions.add_parser("done")
    action.add_argument("stage")
    action = actions.add_parser("plan")
    action.add_argument("--from", dest="start")
    actions.add_parser("status")

    add("stages", lambda a: print("\n".join(STAGES)), "Print the wizard's stage names in order.")

    command = add("role", lambda a: sys.stdout.write(getattr(ROLES[a.role], a.field)),
                  "Print a name derived from a role.")
    command.add_argument("role", choices=sorted(ROLES))
    command.add_argument("field", choices=ROLE_FIELDS)

    command = add("pick-id", lambda a: print(pick_id(sys.stdin.read(), a.name)),
                  "Print the ID of the one entry named --name in a JSON listing on stdin.")
    command.add_argument("--name", required=True)

    command = add("name", lambda a: print(manifest_value(a.key)),
                  "Print a value from the resolved client manifest, such as onepassword.vault.")
    command.add_argument("key")

    command = add("item-title", lambda a: print(item_title(a.key)), "Print a canonical vault item's title.")
    command.add_argument("key", choices=sorted(ITEM_FIELDS))

    command = add("item-category", lambda a: print(item_category(a.key)),
                  "Print a canonical vault item's 1Password category, such as API_CREDENTIAL.")
    command.add_argument("key", choices=sorted(ITEM_FIELDS))

    command = add("find-item", lambda a: print(find_item(a.vault_id, a.key)), "Print a canonical vault item's ID.")
    command.add_argument("key", choices=sorted(ITEM_FIELDS))
    command.add_argument("--vault-id", required=True)

    command = add("store-item", lambda a: store_item(a.key, a.vault_id, stdin_values()),
                  "Store NUL-separated stdin values as a vault item.")
    command.add_argument("key", choices=sorted(key for key, fields in ITEM_FIELDS.items() if fields))
    command.add_argument("--vault-id", required=True)

    command = add("env-sync", lambda a: env_sync(a.role, a.vault_id, a.environment_id),
                  "Copy a role's values from the vault into its Environment.")
    command.add_argument("role", choices=sorted(ROLES))
    command.add_argument("--vault-id", required=True)
    command.add_argument("--environment-id", required=True)

    command = add("check-env", lambda a: check_env(a.role, a.app_id, set(a.forbid_sha256)),
                  "Inside `op run`: check the loaded role values.")
    command.add_argument("role", choices=sorted(ROLES))
    command.add_argument("--app-id", required=True)
    command.add_argument("--forbid-sha256", action="append", default=[])

    command = add(
        "verify-environment",
        lambda a: verify_environment(a.role, a.vault_id, a.environment_id, a.other_environment_id, a.app_id),
        "Check a role's service account and Environment.",
    )
    command.add_argument("role", choices=sorted(ROLES))
    command.add_argument("--vault-id", required=True)
    command.add_argument("--environment-id", required=True)
    command.add_argument("--other-environment-id", required=True)
    command.add_argument("--app-id", required=True)

    command = add("cloudflare-verify", lambda a: cloudflare_verify(a.account_id, stdin_token()),
                  "Verify the token on stdin is active.")
    command.add_argument("--account-id", required=True)
    command = add("cloudflare-zone-id", lambda a: cloudflare_zone_id(a.zone, stdin_token()),
                  "Print a zone ID using the token on stdin.")
    command.add_argument("--zone", required=True)
    command = add("cloudflare-bucket-check",
                  lambda a: cloudflare_bucket_check(a.account_id, a.bucket, stdin_token()),
                  "Check the state bucket's lifecycle rules.")
    command.add_argument("--account-id", required=True)
    command.add_argument("--bucket", required=True)
    command = add("r2-check", r2_check_command, "List the bucket with the R2 key ID and secret on stdin.")
    command.add_argument("--endpoint", required=True)
    command.add_argument("--bucket", required=True)

    args = parser.parse_args(argv)
    if args.manifest:
        # Through the environment, so the `check-env` this helper runs under `op run` reads the same manifest.
        os.environ[MANIFEST_ENV] = os.path.abspath(args.manifest)
    try:
        args.func(args)
    except HelperError as error:
        sys.exit(str(error))


if __name__ == "__main__":
    main()
