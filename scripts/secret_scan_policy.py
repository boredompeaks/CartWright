"""Mirror the global dummy-value allowlists of .gitleaks.toml into .gitguardian.yaml.

``python scripts/secret_scan_policy.py`` rewrites .gitguardian.yaml.
"""

from __future__ import annotations

import re
from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parent.parent

# ^literal$ with every metacharacter escaped: a pattern or an unanchored entry
# could hide a real secret, and GitGuardian can only express literals.
_EXACT = re.compile(r"\^((?:\\[^A-Za-z0-9]|[^\\.^$*+?()\[\]{}|])+)\$")


def literal(entry: str) -> str:
    match = _EXACT.fullmatch(entry)
    if match is None:
        raise ValueError(f"allowlist entry must be an exact ^literal$: {entry}")
    return re.sub(r"\\(.)", r"\1", match[1])


def dummies(config: str) -> list[tuple[str, str]]:
    """(reason, value) for every allowlist that applies everywhere."""
    found = []
    for allowlist in tomllib.loads(config)["allowlists"]:
        if set(allowlist) != {"description", "regexes"}:
            raise ValueError(f"a global allowlist takes exact values only: {allowlist}")
        found += [(allowlist["description"], literal(e)) for e in allowlist["regexes"]]
    return found


def render(config: str) -> str:
    lines = [
        "# GENERATED from the allowlists in .gitleaks.toml.",
        "# Regenerate: python scripts/secret_scan_policy.py",
        "# Read by ggshield. GitGuardian's pull-request check does not document",
        "# reading it: close a finding there on the dashboard or with its Skip buttons.",
        "version: 2",
        "secret:",
        "  ignored_matches:",
    ]
    for reason, value in dummies(config):
        name, match = (text.replace("'", "''") for text in (reason, value))
        lines += [f"    - name: '{name}'", f"      match: '{match}'"]
    return "\n".join(lines) + "\n"


def main() -> None:
    config = (ROOT / ".gitleaks.toml").read_text("utf-8")
    (ROOT / ".gitguardian.yaml").write_text(render(config), "utf-8", newline="\n")


if __name__ == "__main__":
    main()
