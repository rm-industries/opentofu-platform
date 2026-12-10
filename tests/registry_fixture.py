"""Point the stack registry at a temporary fixture for policy tests, in process or in a copied repository."""

import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".github/ci"))
sys.path.insert(0, str(ROOT / "scripts"))
import stacks  # noqa: E402

# The neutral client the policy tests run as, for in-process checks and the scripts they start.
CLIENT_CONFIG = ROOT / "tests/fixtures/opentofu-client.json"
os.environ.setdefault("OPENTOFU_CLIENT_CONFIG", str(CLIENT_CONFIG))

ZONE_STACK = "example-zone"
REPOSITORIES_STACK = "github-repositories"
WEBSITE_STACK = "example-website"
REGISTRY = {
    ZONE_STACK: {
        "root": "stacks/cloudflare/zone/example.com",
        "state_identity": "cloudflare-zone-example-com",
        "credential_profile": "cloudflare-zone",
    },
    REPOSITORIES_STACK: {
        "root": "stacks/github/repositories",
        "state_identity": "github-repositories",
        "credential_profile": "github-repositories",
    },
}
WEBSITE_ENTRY = {
    "root": "stacks/website/example.com",
    "state_identity": "website-hosting-example-com",
    "credential_profile": "website-hosting",
}


def registered_stacks(test, registry=REGISTRY):
    directory = tempfile.TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    repository = Path(directory.name).resolve()
    (repository / "opentofu-stacks.json").write_text(json.dumps(registry))
    for entry in registry.values():
        (repository / entry["root"]).mkdir(parents=True, exist_ok=True)
    patcher = patch.object(stacks, "REPOSITORY", repository)
    patcher.start()
    test.addCleanup(patcher.stop)


def repository_copy(test, registry=REGISTRY):
    """Copy the CI scripts into a temporary repository with this registry, for running them as commands. The copy is
    also the client root for the rest of the test, so the scripts it starts read this registry."""
    directory = tempfile.TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    repository = Path(directory.name).resolve() / "repository"
    for folder in (".github/ci", "scripts"):
        shutil.copytree(ROOT / folder, repository / folder, ignore=shutil.ignore_patterns("__pycache__"))
    (repository / "opentofu-stacks.json").write_text(json.dumps(registry))
    for entry in registry.values():
        (repository / entry["root"]).mkdir(parents=True, exist_ok=True)
    patcher = patch.dict(os.environ, {"OPENTOFU_CLIENT_ROOT": str(repository)})
    patcher.start()
    test.addCleanup(patcher.stop)
    return repository
