"""smartctl.version(): which smartctl `sudo smartctl` runs, from its JSON."""

import json
import subprocess

from drives.tools import smartctl


def _stdout(monkeypatch, text):
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=text, stderr=""))


def test_reads_the_version_from_json(monkeypatch):
    _stdout(monkeypatch, json.dumps({"smartctl": {"version": [7, 5]}}))
    assert smartctl.version() == (7, 5)
    assert smartctl.version() >= smartctl.MIN_VERSION


def test_an_old_version_compares_below_the_minimum(monkeypatch):
    _stdout(monkeypatch, json.dumps({"smartctl": {"version": [7, 2]}}))
    assert smartctl.version() < smartctl.MIN_VERSION


def test_no_output_is_unknown(monkeypatch):
    # sudo refused (no rule for this smartctl): nothing on stdout.
    _stdout(monkeypatch, "")
    assert smartctl.version() is None


def test_outdated_version_is_only_an_old_one(monkeypatch):
    for found, outdated in (((7, 2), (7, 2)), ((7, 4), None), ((7, 5), None), (None, None)):
        monkeypatch.setattr(smartctl, "version", lambda found=found: found)
        assert smartctl.outdated_version() == outdated
