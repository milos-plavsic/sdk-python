from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from scripts.copilot_review_diff import (
    ReviewInputError,
    build_shards,
    inventory_from_diff,
    validate_all_reports,
    validate_final_report,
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
    (repo / "rename-old.txt").write_text("stable rename content\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)

    (repo / "alpha.txt").write_text("new alpha\nsecond line\n", encoding="utf-8")
    (repo / "beta.txt").unlink()
    (repo / "gamma.txt").write_text("new gamma\n", encoding="utf-8")
    special_name = 'quoted "name" \\ backslash.txt'
    (repo / special_name).write_text("new quoted file\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "-N", "--", "gamma.txt", special_name],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "mv", "rename-old.txt", 'renamed "quoted".txt'],
        check=True,
    )
    diff = subprocess.run(
        ["git", "-C", str(repo), "diff", "--find-renames", "--binary", "HEAD"],
        check=True,
        stdout=subprocess.PIPE,
    ).stdout
    return diff, inventory_from_diff(diff)


def test_build_shards_covers_every_file_once(tmp_path: Path) -> None:
    diff, inventory = make_git_diff(tmp_path)
    output = tmp_path / "shards"
    coverage = build_shards(diff, inventory, output, max_files=1, max_bytes=10_000)
    assert coverage["changed_files"] == 5
    assert coverage["shard_count"] == 5
    assert len(set(coverage["filenames"])) == 5
    assert 'quoted "name" \\ backslash.txt' in coverage["filenames"]
    assert 'renamed "quoted".txt' in coverage["filenames"]
    for shard in coverage["shards"]:
        assert (output / shard["diff_file"]).is_file()
        assert json.loads((output / shard["manifest_file"]).read_text())["file_count"] == 1


def test_inventory_uses_git_path_mapping_for_quoted_names_and_renames(tmp_path: Path) -> None:
    diff, inventory = make_git_diff(tmp_path)
    filenames = {item["filename"] for item in inventory}
    assert 'quoted "name" \\ backslash.txt' in filenames
    assert 'renamed "quoted".txt' in filenames
    assert "rename-old.txt" not in filenames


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
    assert validate_all_reports(output / "coverage.json", reports)["changed_files"] == 5
    first_report = reports / "review-001.md"
    replacement = tick + "alpha.txt" + tick
    incorrect = tick + "wrong.txt" + tick
    first_report.write_text(first_report.read_text().replace(replacement, incorrect))
    with pytest.raises(ReviewInputError, match="coverage"):
        validate_all_reports(output / "coverage.json", reports)



def test_final_report_requires_exact_pinned_identity(tmp_path: Path) -> None:
    report = tmp_path / "final-review.md"
    head = "a" * 40
    report.write_text(
        "# Independent Copilot Security Review\n"
        "- PR number: 11\n"
        f"- Exact head SHA: `{head}`\n"
        "- Changed files: 516\n"
        "- Overall verdict: APPROVE WITH NOTES\n"
        "## Findings\nNo actionable findings.\n"
        "## Shard coverage\nAll files accounted for.\n"
        "## Cross-file assessment\nConsistent.\n"
        "## Control assessment\nPASS.\n"
        "## Verification boundaries\nStatic review.\n"
        "## Final recommendation\nHold until protected.\n",
        encoding="utf-8",
    )
    assert validate_final_report(report, "11", head, "516")["head_sha"] == head

    report.write_text(report.read_text().replace(head, head[:38]), encoding="utf-8")
    with pytest.raises(ReviewInputError, match="identity fields"):
        validate_final_report(report, "11", head, "516")
