from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scripts.copilot_review_diff import (
    ReviewInputError,
    build_shards,
    validate_all_reports,
)


def make_git_diff(tmp_path: Path) -> tuple[bytes, list[dict[str, object]]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.invalid"],
        check=True,
    )
    (repo / "alpha.txt").write_text("old alpha\n", encoding="utf-8")
    (repo / "beta.txt").write_text("old beta\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)

    (repo / "alpha.txt").write_text("new alpha\nsecond line\n", encoding="utf-8")
    (repo / "beta.txt").unlink()
    (repo / "gamma.txt").write_text("new gamma\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-N", "gamma.txt"], check=True)
    diff = subprocess.run(
        ["git", "-C", str(repo), "diff", "--binary", "HEAD"],
        check=True,
        stdout=subprocess.PIPE,
    ).stdout
    rows = subprocess.run(
        ["git", "-C", str(repo), "diff", "--numstat", "-z", "HEAD"],
        check=True,
        stdout=subprocess.PIPE,
    ).stdout.split(b"\0")
    inventory: list[dict[str, object]] = []
    for row in rows:
        if not row:
            continue
        added, deleted, filename = row.split(b"\t", 2)
        inventory.append(
            {
                "filename": filename.decode(),
                "additions": int(added),
                "deletions": int(deleted),
                "previous_filename": None,
            }
        )
    return diff, inventory


def test_build_shards_covers_every_file_once(tmp_path: Path) -> None:
    diff, inventory = make_git_diff(tmp_path)
    output = tmp_path / "shards"
    coverage = build_shards(diff, inventory, output, max_files=1, max_bytes=10_000)
    assert coverage["changed_files"] == 3
    assert coverage["shard_count"] == 3
    assert len(set(coverage["filenames"])) == 3
    for shard in coverage["shards"]:
        assert (output / shard["diff_file"]).is_file()
        assert json.loads((output / shard["manifest_file"]).read_text())["file_count"] == 1


def test_rejects_incomplete_inventory(tmp_path: Path) -> None:
    diff, inventory = make_git_diff(tmp_path)
    with pytest.raises(ReviewInputError, match="coverage mismatch"):
        build_shards(diff, inventory[:-1], tmp_path / "shards")


def test_rejects_metadata_line_count_mismatch(tmp_path: Path) -> None:
    diff, inventory = make_git_diff(tmp_path)
    inventory[0]["additions"] = 999
    with pytest.raises(ReviewInputError, match="Line-count mismatch"):
        build_shards(diff, inventory, tmp_path / "shards")


def test_rejects_oversized_single_file_patch(tmp_path: Path) -> None:
    diff, inventory = make_git_diff(tmp_path)
    with pytest.raises(ReviewInputError, match="exceeds the safe review limit"):
        build_shards(diff, inventory, tmp_path / "shards", max_file_bytes=1)


def test_all_shard_reports_must_cover_exact_inventory(tmp_path: Path) -> None:
    diff, inventory = make_git_diff(tmp_path)
    output = tmp_path / "shards"
    coverage = build_shards(diff, inventory, output, max_files=1)
    reports = tmp_path / "reports"
    reports.mkdir()
    tick = chr(96)
    for shard in coverage["shards"]:
        lines = "\n".join("- " + tick + name + tick for name in shard["filenames"])
        (reports / f"review-{shard['shard']}.md").write_text(
            "# Independent Copilot File-Shard Review\n\n"
            "## Findings\nNo actionable findings.\n\n"
            f"## File coverage\n{lines}\n\n"
            "## Control assessment\nPASS\n\n"
            "## Review boundaries\nStatic review only.\n",
            encoding="utf-8",
        )
    assert validate_all_reports(output / "coverage.json", reports)["changed_files"] == 3
    first_report = reports / "review-001.md"
    replacement = tick + "alpha.txt" + tick
    incorrect = tick + "wrong.txt" + tick
    first_report.write_text(first_report.read_text().replace(replacement, incorrect))
    with pytest.raises(ReviewInputError, match="coverage"):
        validate_all_reports(output / "coverage.json", reports)
