"""ML diagnosis with a confidence threshold and a rule fallback (commit 49).

Each cycle both run. The model decides when it can; otherwise the rules do:

    rules = RuleDiagnoser.diagnose(f)        # always, so the leak streak stays current
    no model, or a feature is None           -> rules
    model's best class below 0.6             -> rules ("model unsure")
    model's class fails its evidence check   -> rules ("model overruled")
    otherwise                                -> the model's class, source "ml"

The evidence checks cover where the model is known to be weak (docs/guardian.md,
commit 47): at 120 req/s every class has high CPU, and the model calls slow
dependency, leak and overload windows `cpu_hog`; a leak right after a deploy can
come out as `bad_release`. So the model's answer stands only if the signal that
defines the class is there at all, with the rules' own thresholds:

    cpu_hog      the busiest pod is above hog_cpu_max (0.4 cores), and under
                 high load (rps > overload_rps_x x base_rps) p95 is also above
                 slow_p95_min_s (0.25 s): a hog takes CPU from the requests, so
                 under load it shows in latency; plain overload does not (part 2:
                 hog at peak p95 >= 0.64 s, overload in the rush <= 0.23 s)
    bad_release  the error rate is above leak_max_err (2 %)

This keeps the actions that matter most during a rush (cache on for a slow
dependency, a scale-up for overload) from turning into a restart.

The model is guardian/model.joblib (in the image /srv/guardian/model.joblib),
written by `python -m ml.train` as {model, features, labels, cv, trained_on,
sklearn}. Without it, or if it cannot be loaded, the guardian runs on its rules
and says so once in the log.

Environment: GUARDIAN_MODEL (path), GUARDIAN_ML=off (rules only),
GUARDIAN_ML_MIN_CONFIDENCE (default 0.6).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from guardian.features import FEATURES, Features
from guardian.rules import Diagnosis, RuleDiagnoser

log = logging.getLogger(__name__)

DEFAULT_MODEL = Path(__file__).resolve().parent / "model.joblib"
MIN_CONFIDENCE = 0.6


def load_model(path: Path) -> tuple[Any, dict[str, Any] | None, str | None]:
    """(model, info, problem). model is None when it cannot be used; problem says why."""
    if not path.exists():
        return None, None, f"no model at {path}"
    try:
        import joblib  # scikit-learn's dependency; only needed when there is a model
        import sklearn

        bundle = joblib.load(path)
    except Exception as e:  # a broken file or a missing library must not stop the guardian
        return None, None, f"cannot load {path}: {e}"
    if not isinstance(bundle, dict) or "model" not in bundle:
        return None, None, f"{path} is not a model bundle"
    if tuple(bundle.get("features", ())) != FEATURES:
        return None, None, f"model features {bundle.get('features')} are not {FEATURES}"
    info = {"path": str(path), "trained_on": bundle.get("trained_on"), "cv": bundle.get("cv"),
            "sklearn": bundle.get("sklearn"), "classes": [str(c) for c in bundle["model"].classes_]}
    if bundle.get("sklearn") and bundle["sklearn"] != sklearn.__version__:
        log.warning("model trained with scikit-learn %s, running %s", bundle["sklearn"], sklearn.__version__)
    return bundle["model"], info, None


class HybridDiagnoser:
    """Drop-in for RuleDiagnoser in the control loop: diagnose(f) -> Diagnosis."""

    def __init__(self, model: Any = None, rules: RuleDiagnoser | None = None,
                 min_confidence: float = MIN_CONFIDENCE, info: dict[str, Any] | None = None):
        self.model = model
        self.rules = rules or RuleDiagnoser()
        self.t = self.rules.t  # the loop logs the rules' thresholds at start
        self.min_confidence = min_confidence
        self.info = info

    @classmethod
    def from_env(cls) -> HybridDiagnoser:
        env = os.environ.get
        min_conf = float(env("GUARDIAN_ML_MIN_CONFIDENCE", MIN_CONFIDENCE))
        if env("GUARDIAN_ML", "on") == "off":
            log.warning("GUARDIAN_ML=off: diagnosing with the rules only")
            return cls(min_confidence=min_conf)
        model, info, problem = load_model(Path(env("GUARDIAN_MODEL", str(DEFAULT_MODEL))))
        if problem:
            log.warning("%s; diagnosing with the rules only", problem)
        return cls(model, min_confidence=min_conf, info=info)

    def describe(self) -> dict[str, Any]:
        """For the start event in the decision log."""
        return {"model": self.info, "min_confidence": self.min_confidence} if self.model is not None \
            else {"model": None}

    def diagnose(self, f: Features) -> Diagnosis:
        by_rules = self.rules.diagnose(f)
        if self.model is None:
            return by_rules
        if f.missing:
            return _fallback(by_rules, f"model skipped, missing {', '.join(f.missing)}")

        proba = self.model.predict_proba([f.vector()])[0]
        best = max(range(len(proba)), key=lambda i: proba[i])
        label, conf = str(self.model.classes_[best]), float(proba[best])
        if conf < self.min_confidence:
            return _fallback(by_rules, f"model unsure: {label} {conf:.2f} < {self.min_confidence:.2f}")
        if why := self._implausible(label, f):
            return _fallback(by_rules, f"model overruled: {label} {conf:.2f} but {why}")
        return Diagnosis(label, round(conf, 3), "ml", f"model {label} {conf:.2f} (rules: {by_rules.label})")

    def _implausible(self, label: str, f: Features) -> str | None:
        t = self.rules.t
        if label == "cpu_hog":
            if f.cpu_max is not None and f.cpu_max <= t.hog_cpu_max:
                return f"busiest pod only {f.cpu_max:.2f} cores"
            if f.rps > t.overload_rps_x * t.base_rps and f.p95_s <= t.slow_p95_min_s:
                return f"{f.rps:.0f} req/s with p95 only {f.p95_s * 1000:.0f} ms (overload, not a hog)"
        if label == "bad_release" and f.err is not None and f.err <= t.leak_max_err:
            return f"error rate only {f.err:.1%}"
        return None


def _fallback(d: Diagnosis, why: str) -> Diagnosis:
    return d._replace(reason=f"{d.reason}; {why}")
