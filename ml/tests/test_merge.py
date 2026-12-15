"""ml/merge.py (commit 46): one training CSV from the two laptops' parts."""

from __future__ import annotations

import csv

import pytest

from ml.collect import COLUMNS
from ml.merge import MergeError, main, merge, summary


def part(path, machine, part_no, runs):
    """runs: [(run_suffix, label, n_rows)]"""
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        for suffix, label, n in runs:
            for i in range(n):
                row = dict.fromkeys(COLUMNS, "0")
                row.update(machine=machine, part=str(part_no), run_id=f"{machine}-p{part_no}-{suffix}",
                           label=label, t_s=str(45 + 5 * (n - 1 - i)))  # out of order on purpose
                w.writerow(row)
    return path


def test_merges_both_parts_sorted_by_machine_run_and_time(tmp_path):
    a = part(tmp_path / "a-part1.csv", "lapA", 1, [("01-cpu_hog-low", "cpu_hog", 3)])
    b = part(tmp_path / "b-part2.csv", "lapB", 2, [("02-rush-rush", "normal", 2), ("01-cpu_hog-peak", "cpu_hog", 2)])
    rows = merge([a, b])
    assert len(rows) == 7
    assert [r["machine"] for r in rows] == ["lapA"] * 3 + ["lapB"] * 4
    assert [float(r["t_s"]) for r in rows[:3]] == [45, 50, 55]
    assert rows[3]["run_id"] == "lapB-p2-01-cpu_hog-peak"


def test_a_run_in_two_files_is_refused(tmp_path):
    # the same run in both files would put its windows in two folds
    a = part(tmp_path / "a-part1.csv", "lap", 1, [("01-x", "cpu_hog", 2)])
    b = part(tmp_path / "copy-part1.csv", "lap", 1, [("01-x", "cpu_hog", 2)])
    with pytest.raises(MergeError, match="in both"):
        merge([a, b])


def test_other_columns_are_refused(tmp_path):
    bad = tmp_path / "old-part1.csv"
    bad.write_text("machine,run_id,label\nlap,r1,normal\n")
    with pytest.raises(MergeError, match="columns"):
        merge([bad])


def test_summary_counts_runs_and_rows_per_machine(tmp_path):
    a = part(tmp_path / "a-part1.csv", "lapA", 1, [("01", "cpu_hog", 3)])
    b = part(tmp_path / "b-part2.csv", "lapB", 2, [("01", "cpu_hog", 2), ("02", "normal", 4)])
    s = summary(merge([a, b]))
    assert "| cpu_hog | 2 | 5 | 3 | 2 |" in s
    assert "| normal | 1 | 4 | 0 | 4 |" in s
    assert "| **total** | 3 | 9 | 3 | 6 |" in s


def test_main_writes_the_training_csv(tmp_path, capsys):
    a = part(tmp_path / "a-part1.csv", "lapA", 1, [("01", "cpu_hog", 2)])
    b = part(tmp_path / "b-part2.csv", "lapB", 2, [("01", "normal", 2)])
    out = tmp_path / "training.csv"
    assert main([str(a), str(b), "--out", str(out)]) == 0
    with open(out, newline="") as f:
        assert len(list(csv.DictReader(f))) == 4
    assert "4 rows" in capsys.readouterr().out
