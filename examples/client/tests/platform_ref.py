"""Print the generated callers' common release tag or commit for isolated validation."""
from pathlib import Path
import re

refs = set()
for name in ("adoption", "apply", "plan", "preview"):
    path = Path(".github/workflows") / f"opentofu-{name}.yml"
    prefix = re.escape(f"rm-industries/opentofu-platform/{path}@")
    uses = re.findall(r"^[ \t]*uses:[ \t]*(\S+)", path.read_text(), re.M)
    match = len(uses) == 1 and re.fullmatch(prefix + r"(v[0-9]+\.[0-9]+\.[0-9]+|[0-9a-f]{40})", uses[0])
    if not match or (refs and match[1] not in refs):
        raise SystemExit(f"{path}: pin all callers to the same exact release tag or commit SHA")
    refs.add(match[1])
ref = refs.pop()
print("refs/tags/" + ref if ref.startswith("v") else ref)
