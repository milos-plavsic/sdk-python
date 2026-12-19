#!/usr/bin/env python3
"""Fail-closed inventory validation and sharding for large GitHub PR reviews."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any


class ReviewInputError(RuntimeError):
    """Raised when GitHub's review input is incomplete or inconsistent."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _decode_path(raw: bytes) -> str:
    try:
        value = raw.decode("utf-8", errors="strict")
    except UnicodeError as exc:
        raise ReviewInputError(f"Unsupported filename encoding: {exc}") from exc
    if not value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ReviewInputError("The diff contains an empty or control-character filename.")
    return value


def parse_numstat(diff: bytes) -> list[dict[str, Any]]:
    if not diff or b"diff --git " not in diff:
        raise ReviewInputError("The downloaded response is empty or has no Git diff headers.")
    parsed = subprocess.run(
        ["git", "apply", "--numstat", "-z"],
        input=diff,
        capture_output=True,
        check=False,
    )
    if parsed.returncode != 0:
        detail = parsed.stderr.decode("utf-8", errors="replace")[-2000:]
        raise ReviewInputError(f"Git rejected a malformed or truncated diff: {detail}")
    tokens = parsed.stdout.split(b"\0")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    rows: list[dict[str, Any]] = []
    index = 0
    while index < len(tokens):
        record = tokens[index]
        index += 1
        if not record:
            continue
        fields = record.split(b"\t", 2)
        if len(fields) != 3:
            raise ReviewInputError("Git returned an invalid NUL-delimited numstat record.")
        added_raw, deleted_raw, path_raw = fields
        previous_filename = None
        if not path_raw:
            if index + 1 >= len(tokens):
                raise ReviewInputError("Git returned an incomplete rename record.")
            previous_filename = _decode_path(tokens[index])
            index += 1
            path_raw = tokens[index]
            index += 1
        filename = _decode_path(path_raw)
        try:
            added = None if added_raw == b"-" else int(added_raw.decode("ascii"))
            deleted = None if deleted_raw == b"-" else int(deleted_raw.decode("ascii"))
        except (UnicodeError, ValueError) as exc:
            raise ReviewInputError("Git returned invalid addition/deletion counts.") from exc
        if (added is None) != (deleted is None):
            raise ReviewInputError(f"Inconsistent binary line counts for {filename!r}.")
        rows.append(
            {
                "filename": filename,
                "additions": added,
                "deletions": deleted,
                "previous_filename": previous_filename,
            }
        )
    return rows


def split_file_blocks(diff: bytes) -> list[bytes]:
    blocks = re.split(rb"(?m)(?=^diff --git )", diff)
    blocks = [block for block in blocks if block]
    if not blocks or any(not block.startswith(b"diff --git ") for block in blocks):
        raise ReviewInputError("The diff could not be divided into complete per-file patches.")
    return blocks


def inventory_from_diff(diff: bytes) -> list[dict[str, Any]]:
    """Derive file paths and line counts from a Git-generated exact-commit diff."""
    blocks = split_file_blocks(diff)
    rows = parse_numstat(diff)
    if len(blocks) != len(rows):
        raise ReviewInputError(
            f"Git diff block/numstat mismatch: blocks={len(blocks)}, records={len(rows)}."
        )

    inventory: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        filename = row["filename"]
        if filename in seen:
            raise ReviewInputError(f"Git diff contains a duplicate filename: {filename!r}.")
        seen.add(filename)
        additions = row["additions"]
        deletions = row["deletions"]
        inventory.append(
            {
                "filename": filename,
                "additions": 0 if additions is None else additions,
                "deletions": 0 if deletions is None else deletions,
                "previous_filename": row["previous_filename"],
            }
        )
    return inventory


def validate_inventory_and_diff(
    diff: bytes, file_items: list[dict[str, Any]]
) -> list[tuple[str, bytes]]:
    if not isinstance(file_items, list) or not file_items:
        raise ReviewInputError("GitHub returned an empty changed-file inventory.")
    expected: dict[str, dict[str, Any]] = {}
    for item in file_items:
        if not isinstance(item, dict):
            raise ReviewInputError("GitHub returned a malformed changed-file record.")
        filename = item.get("filename")
        if (
            not isinstance(filename, str)
            or not filename
            or any(ord(char) < 32 or ord(char) == 127 for char in filename)
        ):
            raise ReviewInputError("GitHub returned an invalid changed filename.")
        if filename in expected:
            raise ReviewInputError(f"GitHub returned a duplicate filename: {filename!r}.")
        for field in ("additions", "deletions"):
            value = item.get(field)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ReviewInputError(f"GitHub returned invalid {field} for {filename!r}.")
        previous = item.get("previous_filename")
        if previous is not None and (
            not isinstance(previous, str)
            or not previous
            or any(ord(char) < 32 or ord(char) == 127 for char in previous)
        ):
            raise ReviewInputError("GitHub returned an invalid previous filename.")
        expected[filename] = item

    blocks = split_file_blocks(diff)
    rows = parse_numstat(diff)
    if len(blocks) != len(expected) or len(rows) != len(expected):
        raise ReviewInputError(
            f"Changed-file coverage mismatch: inventory={len(expected)}, "
            f"diff_blocks={len(blocks)}, parsed_records={len(rows)}."
        )

    block_by_name: dict[str, bytes] = {}
    used: set[str] = set()
    for block, row in zip(blocks, rows, strict=True):
        filename = row["filename"]
        row_item = expected.get(filename)
        if row_item is None:
            raise ReviewInputError(
                f"Diff contains a file absent from GitHub's inventory: {filename!r}."
            )
        if filename in used:
            raise ReviewInputError(f"Diff contains a duplicate file record: {filename!r}.")
        # Git's NUL-delimited numstat parser is the authoritative path decoder.
        # Raw headers use Git C-quoting for valid names containing quotes/backslashes.
        if row_item.get("previous_filename") != row.get("previous_filename"):
            raise ReviewInputError(
                f"Rename source mismatch for {filename!r}: "
                f"diff={row.get('previous_filename')!r}, "
                f"inventory={row_item.get('previous_filename')!r}."
            )
        additions, deletions = row["additions"], row["deletions"]
        if additions is None:
            if row_item["additions"] != 0 or row_item["deletions"] != 0:
                raise ReviewInputError(
                    f"Binary diff statistics disagree with GitHub metadata for {filename!r}."
                )
        elif additions != row_item["additions"] or deletions != row_item["deletions"]:
            raise ReviewInputError(
                f"Line-count mismatch for {filename!r}: diff={additions}/{deletions}, "
                f"GitHub={row_item['additions']}/{row_item['deletions']}."
            )
        used.add(filename)
        block_by_name[filename] = block

    if used != set(expected):
        missing = sorted(set(expected) - used)
        raise ReviewInputError(f"Diff omitted files from GitHub's inventory: {missing[:10]!r}.")
    return [(item["filename"], block_by_name[item["filename"]]) for item in file_items]


def build_shards(
    diff: bytes,
    file_items: list[dict[str, Any]],
    output_dir: Path,
    *,
    max_files: int = 20,
    max_bytes: int = 600_000,
    max_file_bytes: int = 4_000_000,
) -> dict[str, Any]:
    if max_files < 1 or max_bytes < 1 or max_file_bytes < 1:
        raise ReviewInputError("Shard limits must be positive integers.")
    ordered_blocks = validate_inventory_and_diff(diff, file_items)
    output_dir.mkdir(parents=True, exist_ok=False)
    groups: list[list[tuple[str, bytes]]] = []
    current: list[tuple[str, bytes]] = []
    current_bytes = 0
    for filename, block in ordered_blocks:
        if len(block) > max_file_bytes:
            raise ReviewInputError(
                f"Single-file patch for {filename!r} exceeds the safe review limit "
                f"({len(block)} > {max_file_bytes} bytes)."
            )
        if current and (len(current) >= max_files or current_bytes + len(block) > max_bytes):
            groups.append(current)
            current = []
            current_bytes = 0
        current.append((filename, block))
        current_bytes += len(block)
    if current:
        groups.append(current)

    shards: list[dict[str, Any]] = []
    for number, group in enumerate(groups, start=1):
        shard_id = f"{number:03d}"
        shard_bytes = b"".join(block for _, block in group)
        diff_name = f"shard-{shard_id}.diff"
        manifest_name = f"shard-{shard_id}.json"
        (output_dir / diff_name).write_bytes(shard_bytes)
        shard = {
            "shard": shard_id,
            "diff_file": diff_name,
            "manifest_file": manifest_name,
            "file_count": len(group),
            "bytes": len(shard_bytes),
            "diff_sha256": _sha256(shard_bytes),
            "filenames": [filename for filename, _ in group],
        }
        (output_dir / manifest_name).write_text(
            json.dumps(shard, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        shards.append(shard)

    inventory = {
        "changed_files": len(file_items),
        "diff_bytes": len(diff),
        "diff_sha256": _sha256(diff),
        "inventory_sha256": _sha256(
            json.dumps(file_items, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ),
        "shard_count": len(shards),
        "shards": shards,
        "filenames": [item["filename"] for item in file_items],
    }
    (output_dir / "coverage.json").write_text(
        json.dumps(inventory, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return inventory


def extract_file_coverage(report: str) -> list[str]:
    lines = report.splitlines()
    try:
        index = lines.index("## File coverage")
    except ValueError as exc:
        raise ReviewInputError("Shard report is missing the '## File coverage' section.") from exc
    tick = re.escape(chr(96))
    pattern = re.compile(r"- " + tick + r"([^" + tick + r"]+)" + tick)
    found: list[str] = []
    for line in lines[index + 1 :]:
        if line.startswith("#"):
            break
        match = pattern.fullmatch(line.strip())
        if match:
            found.append(match.group(1))
    return found


def validate_shard_report(report_path: Path, expected_files: list[str]) -> None:
    if not report_path.is_file() or report_path.is_symlink():
        raise ReviewInputError(f"Missing or unsafe shard report: {report_path.name}.")
    report = report_path.read_text(encoding="utf-8")
    required = (
        "# Independent Copilot File-Shard Review",
        "## Findings",
        "## File coverage",
        "## Control assessment",
        "## Review boundaries",
    )
    for heading in required:
        if heading not in report:
            raise ReviewInputError(f"{report_path.name} is missing {heading!r}.")
    actual = extract_file_coverage(report)
    if len(actual) != len(set(actual)) or set(actual) != set(expected_files):
        raise ReviewInputError(
            f"{report_path.name} coverage does not exactly match its assigned shard."
        )


def validate_all_reports(coverage_path: Path, reports_dir: Path) -> dict[str, Any]:
    coverage = json.loads(coverage_path.read_text(encoding="utf-8"))
    if not isinstance(coverage.get("shards"), list) or not coverage["shards"]:
        raise ReviewInputError("Coverage manifest has no shards.")
    all_expected: list[str] = []
    for shard in coverage["shards"]:
        report_path = reports_dir / f"review-{shard['shard']}.md"
        validate_shard_report(report_path, shard["filenames"])
        all_expected.extend(shard["filenames"])
    if len(all_expected) != coverage["changed_files"]:
        raise ReviewInputError("Shard reports do not cover the complete inventory count.")
    if len(all_expected) != len(set(all_expected)):
        raise ReviewInputError("A changed filename appears in more than one shard.")
    if set(all_expected) != set(coverage["filenames"]):
        raise ReviewInputError("The union of shard reports differs from the complete inventory.")
    return {
        "changed_files": len(all_expected),
        "shard_count": len(coverage["shards"]),
        "inventory_sha256": coverage["inventory_sha256"],
    }


def validate_final_report(
    report_path: Path,
    expected_pr: str,
    expected_head: str,
    expected_count: str,
) -> dict[str, str]:
    """Require exact report identity fields from the pinned review context."""
    if not report_path.is_file() or report_path.is_symlink():
        raise ReviewInputError("Missing or unsafe final review report.")
    if not re.fullmatch(r"[1-9][0-9]*", expected_pr):
        raise ReviewInputError("Expected PR number is invalid.")
    if not re.fullmatch(r"[0-9a-f]{40}", expected_head):
        raise ReviewInputError("Expected head SHA is invalid.")
    if not re.fullmatch(r"[1-9][0-9]*", expected_count):
        raise ReviewInputError("Expected changed-file count is invalid.")

    report = report_path.read_text(encoding="utf-8")
    required_headings = (
        "# Independent Copilot Security Review",
        "## Findings",
        "## Shard coverage",
        "## Cross-file assessment",
        "## Control assessment",
        "## Verification boundaries",
        "## Final recommendation",
    )
    for heading in required_headings:
        if heading not in report:
            raise ReviewInputError(f"Final report is missing required section {heading!r}.")

    fields = {
        "pr_number": re.findall(r"(?m)^- PR number: ([1-9][0-9]*)$", report),
        "head_sha": re.findall(r"(?m)^- Exact head SHA: \x60([0-9a-f]{40})\x60$", report),
        "changed_files": re.findall(r"(?m)^- Changed files: ([1-9][0-9]*)$", report),
    }
    expected = {
        "pr_number": [expected_pr],
        "head_sha": [expected_head],
        "changed_files": [expected_count],
    }
    if fields != expected:
        raise ReviewInputError(
            "Final review report identity fields do not exactly match the pinned PR metadata."
        )
    if not re.search(
        r"(?m)^- Overall verdict: (?:APPROVE|APPROVE WITH NOTES|REQUEST CHANGES|INCONCLUSIVE)$",
        report,
    ):
        raise ReviewInputError("Final review report has no valid overall verdict.")
    return {
        "pr_number": expected_pr,
        "head_sha": expected_head,
        "changed_files": expected_count,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    inventory_parser = subparsers.add_parser("inventory")
    inventory_parser.add_argument("--diff", type=Path, required=True)
    inventory_parser.add_argument("--output", type=Path, required=True)
    build = subparsers.add_parser("build")
    build.add_argument("--diff", type=Path, required=True)
    build.add_argument("--inventory", type=Path, required=True)
    build.add_argument("--output-dir", type=Path, required=True)
    build.add_argument("--max-files", type=int, default=20)
    build.add_argument("--max-bytes", type=int, default=600_000)
    build.add_argument("--max-file-bytes", type=int, default=4_000_000)
    one = subparsers.add_parser("validate-shard")
    one.add_argument("--report", type=Path, required=True)
    one.add_argument("--manifest", type=Path, required=True)
    validate = subparsers.add_parser("validate")
    validate.add_argument("--coverage", type=Path, required=True)
    validate.add_argument("--reports-dir", type=Path, required=True)
    final_report = subparsers.add_parser("validate-final")
    final_report.add_argument("--report", type=Path, required=True)
    final_report.add_argument("--pr-number", required=True)
    final_report.add_argument("--head-sha", required=True)
    final_report.add_argument("--changed-files", required=True)
    args = parser.parse_args()
    try:
        if args.command == "inventory":
            inventory = inventory_from_diff(args.diff.read_bytes())
            args.output.write_text(
                json.dumps(inventory, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            print(json.dumps({"changed_files": len(inventory)}, sort_keys=True))
        elif args.command == "build":
            inventory = json.loads(args.inventory.read_text(encoding="utf-8"))
            if not isinstance(inventory, list):
                raise ReviewInputError("The derived Git inventory must be a JSON array.")
            coverage = build_shards(
                args.diff.read_bytes(),
                inventory,
                args.output_dir,
                max_files=args.max_files,
                max_bytes=args.max_bytes,
                max_file_bytes=args.max_file_bytes,
            )
            print(json.dumps(coverage, sort_keys=True))
        elif args.command == "validate-shard":
            manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
            if not isinstance(manifest.get("filenames"), list):
                raise ReviewInputError("Shard manifest has no filename list.")
            validate_shard_report(args.report, manifest["filenames"])
            print(json.dumps({"validated_files": len(manifest["filenames"])}, sort_keys=True))
        elif args.command == "validate-final":
            result = validate_final_report(
                args.report,
                args.pr_number,
                args.head_sha,
                args.changed_files,
            )
            print(json.dumps(result, sort_keys=True))
        else:
            print(json.dumps(validate_all_reports(args.coverage, args.reports_dir), sort_keys=True))
    except (OSError, json.JSONDecodeError, ReviewInputError) as exc:
        print(f"Copilot review input rejected: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
