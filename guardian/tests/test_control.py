"""Control settings tests (commit 38): the guardian-control ConfigMap, faked."""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from guardian.control import ControlReader


class FakeCore:
    def __init__(self, data=None, error=None):
        self.data, self.error = data, error
        self.calls = []

    def read_namespaced_config_map(self, name, namespace):
        self.calls.append((name, namespace))
        if self.error:
            raise self.error
        return NS(data=self.data)


class Forbidden(Exception):
    status, reason = 403, "Forbidden"


def reader(**kw):
    return ControlReader("guardian", "guardian-control", core=FakeCore(**kw))


@pytest.mark.parametrize(
    "data, paused, dry_run",
    [
        ({"paused": "false", "dry_run": "true"}, False, True),  # the chart's first-install values
        ({"paused": "true", "dry_run": "false"}, True, False),
        ({"paused": " FALSE ", "dry_run": "False"}, False, False),
    ],
)
def test_reads_the_two_flags(data, paused, dry_run):
    r = reader(data=data)
    ctl = r.read()
    assert (ctl.paused, ctl.dry_run, ctl.error) == (paused, dry_run, None)
    assert r._core.calls == [("guardian-control", "guardian")]


def test_names_come_from_the_chart_environment(monkeypatch):
    monkeypatch.setenv("GUARDIAN_CONTROL_NAMESPACE", "ops")
    monkeypatch.setenv("GUARDIAN_CONTROL_CONFIGMAP", "ctl")
    r = ControlReader(core=FakeCore(data={"paused": "false", "dry_run": "false"}))
    r.read()
    assert r._core.calls == [("ctl", "ops")]


def test_unreadable_before_any_good_read_is_dry_run_not_paused():
    ctl = reader(error=Forbidden()).read()
    assert (ctl.paused, ctl.dry_run) == (False, True)
    assert ctl.error == "guardian/guardian-control: 403 Forbidden"


@pytest.mark.parametrize("bad", [{"paused": "yes", "dry_run": "false"}, {"dry_run": "false"}, None])
def test_bad_values_fail_safe(bad):
    ctl = reader(data=bad).read()
    assert ctl.dry_run is True and ctl.error


def test_a_read_failure_keeps_pause_and_forces_dry_run():
    r = reader(data={"paused": "true", "dry_run": "false"})
    assert r.read().paused is True
    r._core.error = Forbidden()
    ctl = r.read()
    assert (ctl.paused, ctl.dry_run) == (True, True)  # never un-paused by an error
    r._core.error = None
    r._core.data = {"paused": "false", "dry_run": "false"}
    assert r.read() == type(ctl)(paused=False, dry_run=False)  # recovers on the next good read
