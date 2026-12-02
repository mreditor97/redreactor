#!/usr/bin/env python3
"""Work out whether the changes since the last edge release reach the app.

The edge app installs the redreactor wheel with pip, so only these changes
make a difference to it:

* anything under ``src/``, which is the code in the wheel
* the parts of ``pyproject.toml`` that pip or the build reads: the runtime
  dependencies, the supported Python versions, the entry points and the
  build settings
* a new version of a runtime dependency in ``uv.lock``, found by following
  redreactor's own dependencies, never its development dependency groups.
  The app doesn't install from the lock file, but a rebuild picks up the
  newer version, so a runtime dependency update is worth shipping

Development dependency updates, CI, tests and documentation are left out.

Usage: edge_changes.py BASE [HEAD]

Prints one reason per line on stderr and ``publish=true`` or
``publish=false`` on stdout, ready for ``$GITHUB_OUTPUT``.
"""

from __future__ import annotations

import subprocess
import sys
import tomllib
from typing import Any

PROJECT_NAME = "redreactor"

# Keys of [project] that change what pip installs or how the app starts.
# Metadata such as the description or URLs is left out
PROJECT_KEYS = (
    "dependencies",
    "optional-dependencies",
    "requires-python",
    "scripts",
    "gui-scripts",
    "entry-points",
)


def git(*args: str) -> str:
    """Run git and return its output."""
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607 - fixed command, arguments from CI
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def read_toml(ref: str, path: str) -> dict[str, Any]:
    """Read a TOML file at a commit, empty if it isn't there."""
    try:
        return tomllib.loads(git("show", f"{ref}:{path}"))
    except subprocess.CalledProcessError:
        return {}


def changed_files(base: str, head: str) -> list[str]:
    """List the files changed between two commits."""
    return git("diff", "--name-only", base, head).splitlines()


def pyproject_changes(base: dict[str, Any], head: dict[str, Any]) -> list[str]:
    """List the pyproject.toml settings that change the installed app."""
    reasons: list[str] = []
    base_project = base.get("project", {})
    head_project = head.get("project", {})
    reasons.extend(
        f"pyproject.toml: project.{key} changed"
        for key in PROJECT_KEYS
        if base_project.get(key) != head_project.get(key)
    )
    if base.get("build-system") != head.get("build-system"):
        reasons.append("pyproject.toml: build-system changed")
    base_backend = base.get("tool", {}).get("uv", {}).get("build-backend")
    head_backend = head.get("tool", {}).get("uv", {}).get("build-backend")
    if base_backend != head_backend:
        reasons.append("pyproject.toml: tool.uv.build-backend changed")
    return reasons


def runtime_packages(lock: dict[str, Any]) -> dict[str, set[str]]:
    """Map each runtime dependency in uv.lock to its locked versions.

    Follows the project's dependencies (and any extras they ask for) but
    never its dev-dependencies, so the development tools are left out.
    """
    packages: dict[str, list[dict[str, Any]]] = {}
    for package in lock.get("package", []):
        packages.setdefault(package["name"], []).append(package)

    versions: dict[str, set[str]] = {}
    seen: set[tuple[str, str]] = set()
    pending: list[tuple[str, str]] = [(PROJECT_NAME, "")]
    while pending:
        name, extra = pending.pop()
        if (name, extra) in seen:
            continue
        seen.add((name, extra))
        for package in packages.get(name, []):
            if name != PROJECT_NAME:
                versions.setdefault(name, set()).add(str(package.get("version")))
            dependencies = (
                package.get("optional-dependencies", {}).get(extra, [])
                if extra
                else package.get("dependencies", [])
            )
            for dependency in dependencies:
                pending.append((dependency["name"], ""))
                pending.extend(
                    (dependency["name"], wanted)
                    for wanted in dependency.get("extra", [])
                )
    return versions


def lock_changes(base: dict[str, Any], head: dict[str, Any]) -> list[str]:
    """List the runtime dependencies that uv.lock moved to another version."""
    base_versions = runtime_packages(base)
    head_versions = runtime_packages(head)
    reasons: list[str] = []
    for name in sorted(base_versions.keys() | head_versions.keys()):
        old = ", ".join(sorted(base_versions.get(name, set()))) or "none"
        new = ", ".join(sorted(head_versions.get(name, set()))) or "none"
        if old != new:
            reasons.append(f"uv.lock: runtime dependency {name} {old} -> {new}")
    return reasons


def reasons_to_publish(base: str, head: str) -> list[str]:
    """List why the changes between two commits reach the app."""
    files = changed_files(base, head)
    reasons = [f"code: {path}" for path in files if path.startswith("src/")]
    if "pyproject.toml" in files:
        reasons += pyproject_changes(
            read_toml(base, "pyproject.toml"),
            read_toml(head, "pyproject.toml"),
        )
    if "uv.lock" in files:
        reasons += lock_changes(read_toml(base, "uv.lock"), read_toml(head, "uv.lock"))
    return reasons


def main() -> int:
    """Print the reasons, and whether to publish."""
    if len(sys.argv) not in (2, 3):
        sys.stderr.write(__doc__ or "")
        return 2
    base = sys.argv[1]
    head = sys.argv[2] if len(sys.argv) == 3 else "HEAD"  # noqa: PLR2004
    reasons = reasons_to_publish(base, head)
    for reason in reasons:
        sys.stderr.write(f"{reason}\n")
    if not reasons:
        sys.stderr.write(
            f"Nothing between {base} and {head} reaches the app: only "
            "development dependencies, CI, tests or documentation changed\n",
        )
    sys.stdout.write(f"publish={'true' if reasons else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
