"""ml/train.py (commit 47) on made-up runs: the cross-validation keeps every run
in one fold, the report has what the guide asks for, and the saved model loads
and predicts in the feature order the guardian uses."""

from __future__ import annotations

import csv
import random

import pytest

pytest.importorskip("sklearn")  # ml/requirements.txt; not in the app's test image yet (commit 48)

import joblib  # noqa: E402
import numpy as np  # noqa: E402
from sklearn.model_selection import GroupKFold  # noqa: E402

from guardian.features import FEATURES  # noqa: E402
from ml.collect import COLUMNS  # noqa: E402
from ml.train import LABELS, TrainError, cross_validate, dataset, load_rows, main, report, train  # noqa: E402

# A typical window of each class: (rps, p95_s, err, cpu, mem_slope, restarts, since_deploy_s)
CENTRES = {
    "normal": (6, 0.05, 0, 0.02, 1e3, 0, 3600),
    "overload": (118, 0.15, 0, 0.2, 5e3, 0, 3600),
    "cpu_hog": (8, 0.13, 0, 0.6, 2e4, 0, 3600),
    "memory_leak": (8, 0.05, 0, 0.05, 4.5e5, 0, 3600),
    "slow_dependency": (8, 0.74, 0, 0.04, 1e3, 0, 3600),
    "bad_release": (8, 0.05, 0.1, 0.04, 1e4, 0, 300),
}


def runs(machine="lapA", part=1, per_label=4, windows=13, seed=0):
    rnd = random.Random(seed)
    rows = []
    for label in LABELS:
        for i in range(per_label):
            run_id = f"{machine}-p{part}-{label}-{i:02d}"
            for w in range(windows):
                row = dict.fromkeys(COLUMNS, "")
                row.update(machine=machine, part=str(part), run_id=run_id, label=label,
                           load=("low", "steady", "peak")[i % 3], method="switch", t_s=str(45 + 5 * w))
                for f, c in zip(FEATURES, CENTRES[label], strict=True):
                    row[f] = str(c * rnd.uniform(0.9, 1.1))
                rows.append(row)
    return rows


def write(path, rows):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows)
    return path


def test_separable_classes_score_high_in_every_fold():
    d = dataset(runs())
    cv = cross_validate(d)
    assert len(cv.folds) == 4 and cv.mean > 0.95
    assert cv.matrix.shape == (6, 6) and cv.matrix.sum() == len(d.y)
    assert set(cv.by_load) == {"low", "steady", "peak"}


def test_a_run_never_sits_on_both_sides_of_a_split():
    d = dataset(runs())
    for train_idx, test_idx in GroupKFold(n_splits=4).split(d.X, d.y, d.groups):
        assert not set(d.groups[train_idx]) & set(d.groups[test_idx])


def test_report_has_folds_mean_spread_and_matrix():
    d = dataset(runs())
    text = report(d, cross_validate(d))
    assert "fold 1:" in text and "fold 4:" in text
    assert "accuracy " in text and " ± " in text and "over 4 folds" in text
    assert "confusion matrix" in text and all(label in text for label in LABELS)
    assert "accuracy by load: low" in text


def test_rows_with_a_missing_feature_are_dropped():
    rows = runs()
    rows[0]["rps"], rows[1]["mem_slope"] = "", "nan"
    d = dataset(rows)
    assert d.dropped == 2 and len(d.y) == len(rows) - 2


def test_unknown_label_and_too_few_runs_are_errors():
    rows = runs(per_label=1)
    with pytest.raises(TrainError, match="cannot fill 4 folds"):
        cross_validate(dataset(rows[:13 * 3]))  # 3 runs
    rows[0]["label"] = "gremlins"
    with pytest.raises(TrainError, match="unknown label"):
        dataset(rows)


def test_saved_model_predicts_in_the_guardians_feature_order(tmp_path):
    data = write(tmp_path / "training.csv", runs())
    out = tmp_path / "model.joblib"
    assert main(["--data", str(data), "--out", str(out)]) == 0
    bundle = joblib.load(out)
    assert bundle["features"] == FEATURES and bundle["labels"] == LABELS
    assert bundle["trained_on"] == {"rows": 6 * 4 * 13, "runs": 24, "machines": ["lapA"]}
    assert 0.95 < bundle["cv"]["mean"] <= 1 and len(bundle["cv"]["folds"]) == 4
    window = np.array([CENTRES["slow_dependency"]], dtype=float)
    assert bundle["model"].predict(window)[0] == "slow_dependency"


def test_final_model_is_trained_on_every_run():
    d = dataset(runs())
    bundle = train(d, cross_validate(d))
    assert bundle["trained_on"]["runs"] == len(set(d.groups))
    assert set(bundle["model"].classes_) == set(LABELS)


def test_parts_are_merged_when_given_separately(tmp_path):
    a = write(tmp_path / "lapA-part1.csv", runs("lapA", 1, per_label=2))
    b = write(tmp_path / "lapB-part2.csv", runs("lapB", 2, per_label=2, seed=1))
    d = dataset(load_rows([a, b]))
    assert sorted(set(d.machines)) == ["lapA", "lapB"] and len(set(d.groups)) == 24


def test_no_data_is_a_clear_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("ml.train.DATA", tmp_path)
    assert main(["--out", str(tmp_path / "m.joblib")]) == 1
    assert "no data" in capsys.readouterr().err


# --- the CI gate (commit 48) ----------------------------------------------------------------


def test_gate_passes_and_writes_the_model(tmp_path, capsys):
    data = write(tmp_path / "training.csv", runs())
    out = tmp_path / "model.joblib"
    assert main(["--data", str(data), "--out", str(out), "--min-accuracy", "0.75"]) == 0
    assert "gate: pass" in capsys.readouterr().out and out.exists()


def test_gate_fails_below_target_and_leaves_no_model(tmp_path, capsys):
    rows = runs()
    rnd = random.Random(1)
    for r in rows:  # labels shuffled: nothing to learn, about 1 in 6 right
        r["label"] = rnd.choice(LABELS)
    data = write(tmp_path / "training.csv", rows)
    out = tmp_path / "model.joblib"
    out.write_bytes(b"stale model from an earlier build")
    assert main(["--data", str(data), "--out", str(out), "--min-accuracy", "0.75"]) == 2
    assert "gate: FAIL" in capsys.readouterr().err
    assert not out.exists()  # `make images` cannot bake it
