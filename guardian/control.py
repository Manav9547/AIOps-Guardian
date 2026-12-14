"""Control settings (commit 38): pause and dry-run, from the guardian-control
ConfigMap (helm/guardian, commit 37), read every cycle.

    paused   "true": no actions at all; decisions are still logged
    dry_run  "true": actions only say what they would do

`make guardian-pause|resume|dry-run|live` (commit 44) edits the ConfigMap, and
the next cycle obeys, so a change takes effect within one cycle (10 s).

Fail-safe: when the ConfigMap cannot be read, or a value is not "true"/"false",
the guardian keeps the last paused value it read and goes to dry-run, so it
never acts on settings it does not know. Before the first good read it is not
paused (decisions are logged) but in dry-run.

The guardian's Role allows `get` on this one ConfigMap and nothing else.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Control:
    paused: bool
    dry_run: bool
    error: str | None = None  # why the safe values are in use


SAFE = Control(paused=False, dry_run=True)


def _flag(data: dict[str, str], key: str) -> bool:
    raw = data.get(key)
    if raw is None:
        raise ValueError(f"no {key!r} key")
    value = str(raw).strip().lower()
    if value not in ("true", "false"):
        raise ValueError(f"{key}={raw!r} (use \"true\" or \"false\")")
    return value == "true"


class ControlReader:
    def __init__(self, namespace: str | None = None, name: str | None = None, core: Any = None):
        self.namespace = namespace or os.environ.get("GUARDIAN_CONTROL_NAMESPACE", "guardian")
        self.name = name or os.environ.get("GUARDIAN_CONTROL_CONFIGMAP", "guardian-control")
        self._core = core
        self.last = SAFE

    def _api(self) -> Any:
        if self._core is None:
            from kubernetes import client, config  # as in collector.py: tests need no kubernetes

            try:
                config.load_incluster_config()
            except config.ConfigException:
                config.load_kube_config()
            self._core = client.CoreV1Api()
        return self._core

    def read(self) -> Control:
        """Never raises."""
        try:
            cm = self._api().read_namespaced_config_map(self.name, self.namespace)
            data = cm.data or {}
            ctl = Control(paused=_flag(data, "paused"), dry_run=_flag(data, "dry_run"))
        except Exception as e:  # unreadable or malformed: fail safe
            status, reason = getattr(e, "status", None), getattr(e, "reason", None)
            why = f"{status} {reason}" if status else str(e).splitlines()[0][:200]
            ctl = Control(paused=self.last.paused, dry_run=True, error=f"{self.namespace}/{self.name}: {why}")
        self.last = ctl
        return ctl
