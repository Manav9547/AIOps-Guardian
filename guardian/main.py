"""Control loop (commit 38): sense, diagnose, act, every 10 s.

    while running:
        ctl = control.read()                          # paused, dry_run (ConfigMap)
        f   = features.build(collector.sample())
        label, confidence, source, reason = diagnose(f)   # model or rules (classifier.py)
        log the decision when the label changes, plus a heartbeat every minute
        if not paused and label != normal and the cooldown is over:
            result = actions.apply(label, dry_run, since_deploy_s)
            log the action; cooldown 90 s
            if result.rolled_back: rollback lockout 10 min

Rules of the loop:
  * One action at a time: actions run one after another in this thread, at
    most one per cycle, and none during the 90 s cooldown after any action
    (also after a failed one, and in dry-run, so dry-run logs what live would do).
  * No second rollback within 10 min. The lockout starts whenever a real
    rollback was attempted (`result.rolled_back`, true even if helm failed
    half-way). During it a bad_release is skipped, and a leak or CPU hog gets
    the rolling restart instead of a rollback (apply() without the deploy age).
  * The HPA floor after a rollback: actions.rollback() re-applies the floor
    that was live before it (commit 36), so the loop does not do it again.
  * Paused: decisions are still logged, nothing is done. Dry-run: actions
    only say what they would do. Both are read every cycle (control.py).

Diagnosis (commit 49): classifier.HybridDiagnoser. The model decides when its
confidence is >= 0.6 and its class passes an evidence check; otherwise the
rules do. Every decision line says which: "source": "ml" or "rules", with
"confidence" (0-1) and the reason, e.g. "model unsure: cpu_hog 0.48 < 0.60".

Decision log: one JSON line per event on stdout; Filebeat ships it to Kibana.

    {"time": "2026-12-11T10:42:07.512Z", "level": "INFO", "component": "guardian",
     "event": "action", "diagnosis": "memory_leak", "confidence": 1.0, "source": "rules",
     "features": {"rps": 41.2, "p95_s": 0.18, "err": 0.004, "cpu": 0.52,
                  "mem_slope": 412000, "restarts": 0, "since_deploy_s": 142},
     "action": "restart", "dry_run": false, "result": "ok", "cooldown_s": 90, ...}

events: start, control (pause/dry-run changed), decision (label changed),
heartbeat (every 60 s), action, skipped (an action was held back: paused or
lockout; logged when the reason changes), prescale (the seasonal load manager
learned a day or changed the floor, commit 42), error (a cycle failed), stop.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, TextIO

from guardian.collector import Collector
from guardian.control import Control, ControlReader
from guardian.features import FeatureBuilder, Features
from guardian.rules import Diagnosis, RuleDiagnoser

log = logging.getLogger("guardian")


@dataclass(frozen=True)
class LoopConfig:
    interval_s: float = 10.0
    cooldown_s: float = 90.0
    lockout_s: float = 600.0
    heartbeat_s: float = 60.0

    @classmethod
    def from_env(cls) -> LoopConfig:
        env = os.environ.get
        d = cls()
        return cls(
            interval_s=float(env("GUARDIAN_INTERVAL_S", d.interval_s)),
            cooldown_s=float(env("GUARDIAN_COOLDOWN_S", d.cooldown_s)),
            lockout_s=float(env("GUARDIAN_LOCKOUT_S", d.lockout_s)),
            heartbeat_s=float(env("GUARDIAN_HEARTBEAT_S", d.heartbeat_s)),
        )


# --- decision log -------------------------------------------------------------------


def _now_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class DecisionLog:
    """JSON lines in the app's shape (time, level, component, message), so
    Logstash dates them and Kibana's live log stream shows them."""

    def __init__(self, out: TextIO | None = None, clock: Callable[[], float] = time.time):
        self.out = out or sys.stdout
        self.clock = clock

    def emit(self, event: str, message: str, level: str = "INFO", **fields: Any) -> dict[str, Any]:
        line = {"time": _now_iso(self.clock()), "level": level, "component": "guardian",
                "event": event, "message": message, **fields}
        self.out.write(json.dumps(line, default=str) + "\n")
        self.out.flush()
        return line


class JsonLogFormatter(logging.Formatter):
    """Warnings from the collector and actions, in the same shape."""

    def format(self, record: logging.LogRecord) -> str:
        line = {"time": _now_iso(record.created), "level": record.levelname, "component": "guardian",
                "event": "log", "logger": record.name, "message": record.getMessage()}
        if record.exc_info:
            line["exc"] = self.formatException(record.exc_info)
        return json.dumps(line, default=str)


# --- the loop ------------------------------------------------------------------------


class Guardian:
    def __init__(
        self,
        collector: Any,
        actions: Any,
        control: Any,
        builder: FeatureBuilder | None = None,
        diagnoser: Any = None,
        loadmgr: Any = None,
        cfg: LoopConfig | None = None,
        decisions: DecisionLog | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self.collector = collector
        self.actions = actions
        self.control = control
        self.builder = builder or FeatureBuilder()
        self.diagnoser = diagnoser or RuleDiagnoser()
        self.cfg = cfg or LoopConfig()
        self.log = decisions or DecisionLog()
        self.monotonic = monotonic
        self.stopping = threading.Event()
        self.loadmgr = loadmgr  # seasonal pre-scaling (commit 42); None = off

        self.cooldown_until = 0.0
        self.lockout_until = 0.0
        self.last_label: str | None = None
        self.last_decision_at = float("-inf")
        self.last_control: Control | None = None
        self.last_skip: tuple[str, str] | None = None

    # One cycle; returns the action result, if any (for tests).
    def cycle(self) -> Any:
        now = self.monotonic()
        ctl = self.control.read()
        self._log_control(ctl)

        f = self.builder.build(self.collector.sample())
        d = self.diagnoser.diagnose(f)
        self._log_decision(d, f, now)
        if self.loadmgr is not None and not ctl.paused:
            # Floor changes for the expected load: every cycle, outside the fault cooldown.
            p = self.loadmgr.tick(dry_run=ctl.dry_run)
            if p is not None:
                self.log.emit("prescale", f"prescale -> {p.action} ({'ok' if p.ok else 'failed'}"
                              f"{', dry-run' if p.dry_run else ''}): {p.detail}",
                              level="INFO" if p.ok else "ERROR", action=p.action, dry_run=p.dry_run,
                              result="ok" if p.ok else "failed", detail=p.detail, floor=p.floor)

        if d.label == "normal":
            self.last_skip = None
            return None
        if ctl.paused:
            self._skip(d, f, "paused", "guardian paused (guardian-control)")
            return None
        if now < self.cooldown_until:
            return None  # the decision lines show the cooldown left
        since_deploy = f.since_deploy_s
        if now < self.lockout_until:
            left = self.lockout_until - now
            if d.label == "bad_release":
                self._skip(d, f, "lockout", f"no second rollback within 10 min ({left:.0f} s left)")
                return None
            # leak / CPU hog: without the deploy age, apply() restarts instead of rolling back
            since_deploy = None

        self.last_skip = None
        result = self.actions.apply(d.label, dry_run=ctl.dry_run, since_deploy_s=since_deploy)
        # From when the action is done, not when the cycle began: a rollback or a
        # restart waits for its rollout (up to 3 min), which would otherwise eat
        # the whole cooldown (commit 43).
        done = self.monotonic()
        self.cooldown_until = done + self.cfg.cooldown_s
        if result.rolled_back:
            self.lockout_until = done + self.cfg.lockout_s
        self._log_action(d, f, result)
        return result

    def run(self, max_cycles: int | None = None) -> None:
        t = getattr(self.diagnoser, "t", None)  # the rules' Thresholds
        describe = getattr(self.diagnoser, "describe", None)  # the model, if any (commit 49)
        self.log.emit("start", "guardian started", interval_s=self.cfg.interval_s, cooldown_s=self.cfg.cooldown_s,
                      lockout_s=self.cfg.lockout_s, thresholds=asdict(t) if t is not None else None,
                      **(describe() if describe else {}))
        n = 0
        while not self.stopping.is_set():
            started = self.monotonic()
            try:
                self.cycle()
            except Exception as e:  # never stop watching because of one bad cycle
                log.exception("cycle failed")
                self.log.emit("error", f"cycle failed: {e}", level="ERROR")
            n += 1
            if max_cycles is not None and n >= max_cycles:
                break
            self.stopping.wait(max(0.0, self.cfg.interval_s - (self.monotonic() - started)))
        self.log.emit("stop", "guardian stopped")

    def stop(self, *_: Any) -> None:
        """SIGTERM: finish the current cycle (and its action), then exit."""
        self.stopping.set()

    # --- logging helpers -------------------------------------------------------------

    def _base(self, d: Diagnosis, f: Features) -> dict[str, Any]:
        return {"diagnosis": d.label, "confidence": d.confidence, "source": d.source, "reason": d.reason,
                "features": f.as_log()}

    def _log_control(self, ctl: Control) -> None:
        if ctl != self.last_control:
            level = "WARNING" if ctl.error else "INFO"
            msg = f"paused={str(ctl.paused).lower()} dry_run={str(ctl.dry_run).lower()}"
            if ctl.error:
                msg += f" (cannot read control settings, using safe values: {ctl.error})"
            self.log.emit("control", msg, level=level, paused=ctl.paused, dry_run=ctl.dry_run, error=ctl.error)
            self.last_control = ctl

    def _log_decision(self, d: Diagnosis, f: Features, now: float) -> None:
        changed = d.label != self.last_label
        if not changed and now - self.last_decision_at < self.cfg.heartbeat_s:
            return
        event = "decision" if changed else "heartbeat"
        msg = f"{d.label}: {d.reason}" if changed or d.label != "normal" else "normal"
        extra: dict[str, Any] = {}
        if now < self.cooldown_until:
            extra["cooldown_left_s"] = round(self.cooldown_until - now)
        if now < self.lockout_until:
            extra["lockout_left_s"] = round(self.lockout_until - now)
        level = "INFO" if d.label == "normal" else "WARNING"
        self.log.emit(event, msg, level=level, **self._base(d, f), **extra)
        self.last_label = d.label
        self.last_decision_at = now

    def _skip(self, d: Diagnosis, f: Features, why: str, msg: str) -> None:
        key = (d.label, why)
        if key != self.last_skip:
            self.log.emit("skipped", f"{d.label}: no action, {msg}", level="WARNING", skipped=why, **self._base(d, f))
            self.last_skip = key

    def _log_action(self, d: Diagnosis, f: Features, r: Any) -> None:
        result = "ok" if r.ok else "failed"
        level = "INFO" if r.ok else "ERROR"
        extra = {k: v for k, v in {
            "bad_tag": r.bad_tag, "blocked": r.blocked or None, "good_tag": r.good_tag,
            "revision_from": r.revision_from, "revision_to": r.revision_to, "floor": r.floor,
            "pods": r.pods or None, "steps": r.steps or None,
        }.items() if v is not None}
        self.log.emit(
            "action", f"{d.label} -> {r.action} ({result}{', dry-run' if r.dry_run else ''}): {r.detail}",
            level=level, **self._base(d, f), action=r.action, dry_run=r.dry_run, result=result,
            detail=r.detail, rolled_back=r.rolled_back, cooldown_s=self.cfg.cooldown_s,
            lockout_s=self.cfg.lockout_s if r.rolled_back else None, **extra,
        )


def main() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLogFormatter())
    logging.basicConfig(level=logging.WARNING, handlers=[handler])

    from guardian.actions import Actions  # B's modules; imported here so tests can use fakes
    from guardian.classifier import HybridDiagnoser
    from guardian.loadmgr import LoadManager

    actions = Actions()
    # GUARDIAN_PRESCALE=off turns the seasonal pre-scaler (commit 42) off.
    loadmgr = None if os.environ.get("GUARDIAN_PRESCALE", "on") == "off" else LoadManager(actions)
    g = Guardian(collector=Collector(), actions=actions, control=ControlReader(), cfg=LoopConfig.from_env(),
                 diagnoser=HybridDiagnoser.from_env(), loadmgr=loadmgr)
    signal.signal(signal.SIGTERM, g.stop)
    signal.signal(signal.SIGINT, g.stop)
    g.run()


if __name__ == "__main__":
    main()
