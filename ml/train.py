"""Train and evaluate the guardian's classifier (commit 47).

    python -m ml.train                  # ml/data/training.csv, or the *-part*.csv files merged
    python -m ml.train --data x.csv --out /tmp/model.joblib
    python -m ml.train --min-accuracy 0.90     # the CI gate (commit 48)

A random forest on the seven features of guardian/features.py, evaluated with
4-fold cross-validation grouped by run (guide v2, Phase 6): every window of a
run, and both labels of a rush run, are tested together, so a run's
neighbouring windows never sit on both sides of a split. Prints the accuracy of
each fold, the mean ± spread, a confusion matrix from the cross-validated
predictions and the accuracy per load level (the peak-load runs included),
then fits the final model on all runs and saves it to guardian/model.joblib.

The saved file is a dict: the model, the feature order it expects, the labels,
the cross-validation result (commit 48 gates on cv["mean"]) and what it was
trained on. *.joblib is not committed: CI builds it with `make train`.

The gate (commit 48): with --min-accuracy, a cross-validated mean below it
exits 2 and writes no model (a stale one at --out is removed), so a build can
never bake a model that failed the gate into the guardian image.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import joblib
import numpy as np
import sklearn
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import accuracy_score, confusion_matrix
from sklearn.model_selection import GroupKFold

from guardian.features import FEATURES
from ml.merge import DATA, MergeError, merge, read

REPO = Path(__file__).resolve().parent.parent
MODEL = REPO / "guardian" / "model.joblib"
# Same order as the confusion matrix in the report: the two load classes, then the faults.
LABELS = ("normal", "overload", "cpu_hog", "memory_leak", "slow_dependency", "bad_release")
N_SPLITS = 4


class TrainError(Exception):
    pass


@dataclass
class Dataset:
    X: np.ndarray
    y: np.ndarray
    groups: np.ndarray  # run_id: the cross-validation group
    loads: np.ndarray
    machines: np.ndarray
    dropped: int = 0  # rows with a missing feature


@dataclass
class CVResult:
    folds: list[float]
    pred: np.ndarray
    matrix: np.ndarray
    by_load: dict[str, float] = field(default_factory=dict)

    @property
    def mean(self) -> float:
        return float(np.mean(self.folds))

    @property
    def std(self) -> float:
        return float(np.std(self.folds))


def load_rows(paths: list[Path] | None = None) -> list[dict]:
    """The merged training CSV, or the per-laptop parts merged in memory (with
    ml/merge.py's checks) while training.csv has not been written yet."""
    if paths:
        return merge(paths) if len(paths) > 1 else read(paths[0])
    training = DATA / "training.csv"
    if training.exists():
        return read(training)
    parts = sorted(DATA.glob("*-part*.csv"))
    if not parts:
        raise TrainError(f"no data: neither {training} nor {DATA}/*-part*.csv")
    return merge(parts)


def dataset(rows: list[dict]) -> Dataset:
    keep, dropped = [], 0
    for r in rows:
        if r["label"] not in LABELS:
            raise TrainError(f"unknown label {r['label']!r} in run {r['run_id']}")
        try:
            values = [float(r[f]) for f in FEATURES]
        except (TypeError, ValueError):  # "" from a missing feature
            dropped += 1
            continue
        if not all(np.isfinite(values)):
            dropped += 1
            continue
        keep.append((values, r))
    if not keep:
        raise TrainError("no usable rows")
    return Dataset(
        X=np.array([v for v, _ in keep], dtype=float),
        y=np.array([r["label"] for _, r in keep]),
        groups=np.array([r["run_id"] for _, r in keep]),
        loads=np.array([r["load"] for _, r in keep]),
        machines=np.array([r["machine"] for _, r in keep]),
        dropped=dropped,
    )


def model(seed: int = 0) -> RandomForestClassifier:
    # The guide's settings; balanced weights because rush runs give fewer
    # windows per class than the fault runs.
    return RandomForestClassifier(n_estimators=200, class_weight="balanced", random_state=seed)


def cross_validate(d: Dataset, n_splits: int = N_SPLITS, seed: int = 0) -> CVResult:
    """GroupKFold by run. One fit per fold gives both the fold accuracies and
    the out-of-fold predictions (cross_val_score + cross_val_predict would fit
    every fold twice)."""
    n_runs = len(set(d.groups))
    if n_runs < n_splits:
        raise TrainError(f"{n_runs} runs cannot fill {n_splits} folds")
    pred = np.empty_like(d.y)
    folds = []
    for train_idx, test_idx in GroupKFold(n_splits=n_splits).split(d.X, d.y, d.groups):
        m = model(seed).fit(d.X[train_idx], d.y[train_idx])
        pred[test_idx] = m.predict(d.X[test_idx])
        folds.append(accuracy_score(d.y[test_idx], pred[test_idx]))
    by_load = {load: accuracy_score(d.y[d.loads == load], pred[d.loads == load]) for load in sorted(set(d.loads))}
    return CVResult(folds, pred, confusion_matrix(d.y, pred, labels=list(LABELS)), by_load)


def report(d: Dataset, cv: CVResult) -> str:
    runs: dict[str, set[str]] = defaultdict(set)
    for label, run in zip(d.y, d.groups, strict=True):
        runs[label].add(run)
    rows = Counter(d.y)
    lines = [
        f"data: {len(d.y)} windows from {len(set(d.groups))} runs on {', '.join(sorted(set(d.machines)))}"
        + (f" ({d.dropped} rows with a missing feature dropped)" if d.dropped else ""),
        "  " + ", ".join(f"{label} {rows[label]} ({len(runs[label])} runs)" for label in LABELS),
        "",
        f"{len(cv.folds)}-fold cross-validation, grouped by run:",
        "  " + "  ".join(f"fold {i + 1}: {a:.3f}" for i, a in enumerate(cv.folds)),
        f"accuracy {cv.mean:.2f} ± {cv.std:.2f} over {len(cv.folds)} folds",
        "",
        "confusion matrix (rows: true label, columns: predicted), cross-validated:",
    ]
    short = [label[:9] for label in LABELS]
    width = max(len(label) for label in LABELS)
    lines.append(" " * (width + 2) + " ".join(f"{s:>9}" for s in short))
    for label, counts in zip(LABELS, cv.matrix, strict=True):
        lines.append(f"  {label:<{width}}" + " ".join(f"{c:>9}" for c in counts))
    lines += ["", "accuracy by load: " + ", ".join(f"{k} {v:.2f}" for k, v in cv.by_load.items())]
    return "\n".join(lines)


def train(d: Dataset, cv: CVResult, seed: int = 0) -> dict:
    """The final model, fitted on every run."""
    return {
        "model": model(seed).fit(d.X, d.y),
        "features": FEATURES,
        "labels": LABELS,
        "cv": {"mean": cv.mean, "std": cv.std, "folds": cv.folds, "n_splits": len(cv.folds)},
        "trained_on": {
            "rows": int(len(d.y)),
            "runs": len(set(d.groups)),
            "machines": sorted(set(d.machines)),
        },
        "sklearn": sklearn.__version__,  # a model loads reliably only with the same version
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Train the guardian's classifier with 4-fold cross-validation by run.")
    p.add_argument("--data", type=Path, nargs="+", help="CSV(s) from ml/collect.py; default ml/data/training.csv")
    p.add_argument("--out", type=Path, default=MODEL)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--min-accuracy", type=float, metavar="X",
                   help="fail (exit 2, no model) if the cross-validated mean accuracy is below X")
    a = p.parse_args(argv)
    try:
        d = dataset(load_rows(a.data))
        cv = cross_validate(d, seed=a.seed)
    except (TrainError, MergeError) as e:
        print(f"train: {e}", file=sys.stderr)
        return 1
    print(report(d, cv))
    if a.min_accuracy is not None:
        if cv.mean < a.min_accuracy:
            a.out.unlink(missing_ok=True)
            print(f"\ngate: FAIL, mean accuracy {cv.mean:.3f} < target {a.min_accuracy:.3f}; no model written",
                  file=sys.stderr)
            return 2
        print(f"\ngate: pass, mean accuracy {cv.mean:.3f} >= target {a.min_accuracy:.3f}")
    bundle = train(d, cv, seed=a.seed)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, a.out)
    print(f"\nfinal model on all {bundle['trained_on']['runs']} runs -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
