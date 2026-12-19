#!/usr/bin/env python3
"""Trusted fail-closed policy for Copilot implementation patches."""

from __future__ import annotations

import subprocess
import sys

PROTECTED_DIRECTORIES = (".github/", "scripts/", "tests/")
PROTECTED_NAMES = {
    ".gitattributes",
    ".gitignore",
    ".gitmodules",
    ".gitleaks.toml",
    ".gitleaks.yml",
    ".gitleaks.yaml",
    ".gitleaksignore",
    "gitleaks.toml",
    "gitleaks.yml",
    "gitleaks.yaml",
    "gitleaksignore",
    ".mypy.ini",
    ".python-version",
    ".ruff.toml",
    ".coveragerc",
    "agents.md",
    "conftest.py",
    "generator.json",
    "manifest.in",
    "mypy.ini",
    "pyproject.toml",
    "pytest.ini",
    "ruff.toml",
    "setup.cfg",
    "setup.py",
    "sitecustomize.py",
    "tox.ini",
    "usercustomize.py",
    "uv.lock",
    "uv.toml",
}
VALIDATION_MODULES = {
    "build",
    "hatchling",
    "mypy",
    "packaging",
    "pluggy",
    "pytest",
    "ruff",
}
ALLOWED_GIT_MODES = {"000000", "100644", "100755"}


def reject(message: str) -> None:
    print(f"Rejected Copilot patch: {message}", file=sys.stderr)
    raise SystemExit(1)


def reject_ignored_untracked() -> None:
    ignored = subprocess.check_output(
        ["git", "ls-files", "--others", "--ignored", "--exclude-standard", "-z"]
    )
    ignored_paths = [path for path in ignored.split(b"\\0") if path]
    if ignored_paths:
        reject(
            f"workspace contains {len(ignored_paths)} ignored untracked path(s); "
            "ignored files are not eligible for verification or publication."
        )


def changed_paths(base_sha: str) -> list[tuple[str, str, str]]:
    # Refuse hidden workspace state before intent-to-add stages normal new files.
    reject_ignored_untracked()
    # Include new, otherwise-untracked files in the raw Git diff.
    subprocess.run(
        ["git", "add", "-N", "--", "."],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    raw = subprocess.check_output(
        ["git", "diff", "--raw", "--no-renames", "-z", base_sha, "--", "."]
    )
    records = raw.split(b"\0")
    if records and records[-1] == b"":
        records.pop()
    if len(records) % 2:
        reject("Git returned a malformed NUL-delimited raw diff.")

    parsed: list[tuple[str, str, str]] = []
    for offset in range(0, len(records), 2):
        try:
            header = records[offset].decode("ascii", errors="strict")
            path = records[offset + 1].decode("utf-8", errors="strict")
        except UnicodeError:
            reject("A changed path or Git mode record uses an unsupported encoding.")

        fields = header.split()
        if len(fields) != 5 or not fields[0].startswith(":"):
            reject("Git returned a malformed raw diff record.")

        old_mode = fields[0][1:]
        new_mode = fields[1]
        if old_mode == "120000" or new_mode == "120000":
            reject(f"Symlinks are not permitted: {path!r}.")
        if old_mode == "160000" or new_mode == "160000":
            reject(f"Git submodules are not permitted: {path!r}.")
        if old_mode not in ALLOWED_GIT_MODES or new_mode not in ALLOWED_GIT_MODES:
            reject(f"Unsupported Git file mode for {path!r}.")
        if (
            not path
            or path.startswith("/")
            or "\\" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))
            or any(ord(char) < 32 or ord(char) == 127 for char in path)
        ):
            reject(f"Invalid changed path: {path!r}.")

        parsed.append((path, old_mode, new_mode))
    return parsed


def is_protected(path: str) -> bool:
    normalized = path.casefold()
    parts = normalized.split("/")
    if not parts or any(part in {"", ".", ".."} for part in parts):
        return True

    if any(normalized.startswith(prefix) for prefix in PROTECTED_DIRECTORIES):
        return True

    for part in parts:
        if part in PROTECTED_NAMES:
            return True
        if part.endswith(".pth") or part.endswith(".lock") or part.endswith("_test.py"):
            return True
        if part.startswith("test_") and part.endswith(".py"):
            return True
        if part.startswith("requirements") and part.endswith((".txt", ".in")):
            return True

    # The repository root is on sys.path for the checker's -m invocations.
    # Reject both modules and package directories that could shadow its tools.
    root_entry = parts[0]
    root_module = root_entry[:-3] if root_entry.endswith(".py") else root_entry
    if root_module in VALIDATION_MODULES:
        return True

    return False


def main() -> None:
    if len(sys.argv) != 2:
        reject("expected exactly one argument: the recorded base commit SHA.")
    base_sha = sys.argv[1]
    if len(base_sha) != 40 or any(ch not in "0123456789abcdef" for ch in base_sha):
        reject("the recorded base commit SHA is invalid.")

    changes = changed_paths(base_sha)
    violations = [path for path, _old_mode, _new_mode in changes if is_protected(path)]
    if violations:
        sample = ", ".join(repr(path) for path in violations[:10])
        reject(f"patch changes protected verification inputs: {sample}")

    print(
        f"Trusted patch policy passed: {len(changes)} changed path(s); "
        "no protected inputs, tool-shadow paths, symlinks, or submodules."
    )


if __name__ == "__main__":
    main()
