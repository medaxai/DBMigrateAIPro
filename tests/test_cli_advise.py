"""Smoke tests for `python main.py advise` CLI command."""
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

# Importing main.py registers all click commands on the `cli` group.
import main


FIX = Path(__file__).parent / "fixtures" / "oracle"


@pytest.fixture()
def runner():
    return CliRunner()


def test_advise_text_format_on_bitmap_index(runner):
    res = runner.invoke(
        main.cli,
        ["--no-ui", "advise",
         "-i", str(FIX / "indexes" / "bitmap_index.sql")],
    )
    assert res.exit_code == 0, res.output
    assert "Auto-converted" in res.output
    assert "Gaps requiring review" in res.output
    # Bitmap is a known gap → must surface BRIN suggestion
    assert "BRIN" in res.output


def test_advise_json_format_emits_valid_json(runner):
    res = runner.invoke(
        main.cli,
        ["--no-ui", "advise",
         "-i", str(FIX / "indexes" / "bitmap_index.sql"),
         "--format", "json"],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["summary"]["total"] == 1
    assert payload["summary"]["gaps"] == 1
    assert payload["gaps"][0]["construct"] == "index"
    # Original Oracle text preserved for audit
    assert "BITMAP" in payload["gaps"][0]["original"].upper()


def test_advise_markdown_format_emits_headings(runner):
    res = runner.invoke(
        main.cli,
        ["--no-ui", "advise",
         "-i", str(FIX / "plsql" / "autonomous_transaction.sql"),
         "--format", "markdown"],
    )
    assert res.exit_code == 0, res.output
    assert "# Migration Advisor Report" in res.output
    assert "## Gaps requiring review" in res.output
    assert "**Reason:**" in res.output and "**Suggestion:**" in res.output


def test_advise_writes_output_file(runner, tmp_path):
    out = tmp_path / "report.json"
    res = runner.invoke(
        main.cli,
        ["--no-ui", "advise",
         "-i", str(FIX / "indexes" / "bitmap_index.sql"),
         "-o", str(out),
         "--format", "json"],
    )
    assert res.exit_code == 0, res.output
    assert out.exists() and out.stat().st_size > 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["summary"]["total"] == 1


def test_advise_classifies_three_construct_kinds(runner):
    """Mix one of each: index, partition, PL/SQL — all three should appear."""
    res = runner.invoke(
        main.cli,
        ["--no-ui", "advise",
         "-i", str(FIX / "indexes" / "bitmap_index.sql"),
         "-i", str(FIX / "partitions" / "interval_daily.sql"),
         "-i", str(FIX / "plsql" / "autonomous_transaction.sql"),
         "--format", "json"],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["summary"]["total"] == 3
    constructs = {g["construct"] for g in payload["gaps"]}
    assert {"index", "partition", "plsql"} <= constructs
