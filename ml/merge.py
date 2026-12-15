"""Merge the per-laptop collection CSVs into one training file (commit 46).

    python -m ml.merge                      # ml/data/*-part*.csv -> ml/data/training.csv
    python -m ml.merge a.csv b.csv --out x.csv

Each part comes from `ml/collect.py --part N` on one laptop. The merge checks
that every file has collect.py's columns, that no run_id appears twice (a run
split across files would leak between cross-validation folds), and prints the
rows and runs per class and machine for ml/DATA.md.
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter, defaultdict
from pathlib import Path

from ml.collect import COLUMNS

DATA = Path(__file__).resolve().parent / "data"


class MergeError(Exception):
    pass


def read(path: Path) -> list[dict]:
    with open(path, newline="") as f:
        r = csv.DictReader(f)
        if r.fieldnames != COLUMNS:
            raise MergeError(f"{path}: columns {r.fieldnames} are not collect.py's {COLUMNS}")
        return list(r)


def merge(paths: list[Path]) -> list[dict]:
    if not paths:
        raise MergeError("no input files")
    rows: list[dict] = []
    owner: dict[str, Path] = {}
    for path in paths:
        part_rows = read(path)
        for run_id in {r["run_id"] for r in part_rows}:
            if run_id in owner:
                raise MergeError(f"run {run_id} is in both {owner[run_id]} and {path}")
            owner[run_id] = path
        rows.extend(part_rows)
    parts = {r["part"] for r in rows}
    if parts != {"1", "2"}:
        print(f"warning: parts present: {sorted(parts)} (expected 1 and 2)", file=sys.stderr)
    rows.sort(key=lambda r: (r["machine"], r["run_id"], float(r["t_s"])))
    return rows


def summary(rows: list[dict]) -> str:
    runs: dict[str, set[str]] = defaultdict(set)
    n_rows: Counter[str] = Counter()
    per_machine: Counter[tuple[str, str]] = Counter()
    for r in rows:
        runs[r["label"]].add(r["run_id"])
        n_rows[r["label"]] += 1
        per_machine[(r["label"], r["machine"])] += 1
    machines = sorted({r["machine"] for r in rows})
    lines = ["| label | runs | rows | " + " | ".join(f"rows on {m}" for m in machines) + " |",
             "|---|---|---|" + "---|" * len(machines)]
    for label in sorted(n_rows):
        lines.append(f"| {label} | {len(runs[label])} | {n_rows[label]} | "
                     + " | ".join(str(per_machine[(label, m)]) for m in machines) + " |")
    all_runs = {r["run_id"] for r in rows}
    lines.append(f"| **total** | {len(all_runs)} | {len(rows)} | "
                 + " | ".join(str(sum(v for (_, m), v in per_machine.items() if m == mm)) for mm in machines) + " |")
    return "\n".join(lines)


def write(rows: list[dict], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Merge collection CSVs into ml/data/training.csv.")
    p.add_argument("inputs", nargs="*", type=Path, help="default: ml/data/*-part*.csv")
    p.add_argument("--out", type=Path, default=DATA / "training.csv")
    a = p.parse_args(argv)
    inputs = a.inputs or sorted(DATA.glob("*-part*.csv"))
    try:
        rows = merge(inputs)
    except MergeError as e:
        print(f"merge: {e}", file=sys.stderr)
        return 1
    write(rows, a.out)
    print(f"{len(rows)} rows from {', '.join(str(p) for p in inputs)} -> {a.out}")
    print(summary(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
