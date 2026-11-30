"""Step 5: grouping, holding back repeats, critical reminders."""
import threading
import time
from datetime import timedelta

import pytest

from database import db
from notifications import Channel, Dispatcher, Event, Severity, format, history, sources
from settings import cfg
from system_utils import clock


@pytest.fixture(autouse=True)
def _init_db(isolated_data_dir):
    db.init()


class FakeChannel(Channel):
    def __init__(self, channel_id="phone", fail_times=0, **kw):
        super().__init__(channel_id, channel_id, **{"min_severity": Severity.INFO, **kw})
        self.fail_times = fail_times
        self.sent = []

    def send(self, notification):
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("connection refused")
        self.sent.append(notification)


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            return self.t

    def advance(self, seconds, dispatcher):
        with self.lock:
            self.t += seconds
        dispatcher.poke()


@pytest.fixture
def run():
    started = []

    def make(channels, **kw):
        d = Dispatcher(channels=lambda: channels, **kw)
        d.start()
        started.append(d)
        return d

    yield make
    for d in started:
        d.stop()


def _event(title="sdb: health Degraded (60)", severity=Severity.WARNING, **kw):
    return Event(**{"kind": "health", "severity": severity, "title": title, "drive_guid": "g1", **kw})


def _deliveries(nid):
    return [(d.channel_id, d.status) for d in history.get(nid).deliveries]


# --- grouping ---------------------------------------------------------------------

def test_events_arriving_together_go_out_as_one_message(run):
    clock, channel = FakeClock(), FakeChannel()
    d = run([channel], monotonic=clock, group_seconds=lambda: 60, gather_seconds=5)
    ids = [d.emit(_event(f"sd{c}: Initial Scan finished", Severity.NOTICE, kind="batch")) for c in "bcd"]
    assert d.wait_idle() and channel.sent == []          # still gathering
    clock.advance(5, d)
    assert d.wait_idle()
    [message] = channel.sent
    assert message.title == "3 notifications (3 notices)" and message.kind == "group"
    assert [n["id"] for n in message.facts["notifications"]] == ids
    assert all(_deliveries(i) == [("phone", "sent")] for i in ids)


def test_more_within_the_window_wait_for_it_to_end(run):
    clock, channel = FakeClock(), FakeChannel()
    d = run([channel], monotonic=clock, group_seconds=lambda: 60, gather_seconds=5)
    d.emit(_event())
    clock.advance(5, d)
    assert d.wait_idle() and len(channel.sent) == 1
    d.emit(_event("sdc: temperature 58 °C (limit 55 °C)", kind="temperature", key="temp_over:g2"))
    clock.advance(30, d)
    assert d.wait_idle() and len(channel.sent) == 1      # window still open
    clock.advance(30, d)
    assert d.wait_idle() and len(channel.sent) == 2
    assert channel.sent[1].title == "sdc: temperature 58 °C (limit 55 °C)"   # alone: sent as itself


def test_grouping_off_sends_at_once(run):
    channel = FakeChannel()
    d = run([channel], group_seconds=lambda: 0, gather_seconds=5)
    d.emit(_event())
    assert d.wait_idle() and len(channel.sent) == 1


def test_a_failed_group_is_retried_together(run):
    clock, channel = FakeClock(), FakeChannel(fail_times=1)
    d = run([channel], monotonic=clock, group_seconds=lambda: 60, gather_seconds=5, retry_delays=(30.0,))
    a, b = d.emit(_event()), d.emit(_event("sdc: health Degraded (61)"))
    clock.advance(5, d)
    assert d.wait_idle()
    assert _deliveries(a) == _deliveries(b) == [("phone", "pending")]
    clock.advance(30, d)
    assert d.wait_idle()
    assert len(channel.sent) == 1 and channel.sent[0].title.startswith("2 notifications")
    assert history.get(a).deliveries[0].attempts == 2


def test_group_message_lists_worst_first():
    def stored(sev, title, body):
        return history.get(db.record_notification(_event(title, sev, body=body), clock.now_iso(), []))
    g = format.group([stored(Severity.WARNING, "sdb: pending sectors 0 → 8", "Pending sectors rose.\nDrive: x"),
                      stored(Severity.CRITICAL, "sdc: SMART overall health check FAILED", "The drive reports it is failing."),
                      stored(Severity.WARNING, "sdd: temperature 58 °C", "")])
    assert g.severity == Severity.CRITICAL
    assert g.title == "3 notifications (1 critical, 2 warnings)"
    assert g.body.splitlines()[:3] == ["[CRITICAL] sdc: SMART overall health check FAILED",
                                      "    The drive reports it is failing.",
                                      "[WARNING] sdb: pending sectors 0 → 8"]


# --- repeats ----------------------------------------------------------------------

def test_a_repeat_is_logged_but_held_back(run):
    channel = FakeChannel()
    d = run([channel], repeat_hours=lambda: 6)
    first = d.emit(_event("sdb: pending sectors 0 → 2", key="pending:g1", kind="sectors"))
    assert d.wait_idle()
    again = d.emit(_event("sdb: pending sectors 2 → 3", key="pending:g1", kind="sectors"))
    assert d.wait_idle()
    assert len(channel.sent) == 1
    [delivery] = history.get(again).deliveries
    assert delivery.status == "skipped" and "held back for 6 h" in delivery.error
    assert _deliveries(first) == [("phone", "sent")]


def test_getting_worse_or_clearing_always_goes_out(run):
    channel = FakeChannel()
    d = run([channel], repeat_hours=lambda: 6)
    d.emit(_event(key="health_band:g1"))
    assert d.wait_idle()
    worse = d.emit(_event("sdb: health Critical (9)", Severity.CRITICAL, key="health_band:g1"))
    cleared = d.emit(_event("sdb: health back to Healthy", Severity.INFO, key="health_band:g1", resolves=True))
    assert d.wait_idle()
    assert _deliveries(worse) == _deliveries(cleared) == [("phone", "sent")]


def test_repeats_are_per_channel_and_expire(run, monkeypatch):
    phone, mail = FakeChannel("phone"), FakeChannel("mail", min_severity=Severity.CRITICAL)
    d = run([phone, mail], repeat_hours=lambda: 6)
    d.emit(_event(key="temp_over:g1"))
    assert d.wait_idle()
    later = clock.now() + timedelta(hours=7)
    monkeypatch.setattr(clock, "now", lambda: later)
    again = d.emit(_event(key="temp_over:g1"))
    assert d.wait_idle()
    assert _deliveries(again) == [("phone", "sent")] and len(phone.sent) == 2


def test_skipped_repeats_dont_count_as_the_channels_last_delivery(run):
    d = run([FakeChannel()], repeat_hours=lambda: 6)
    d.emit(_event(key="k"))
    assert d.wait_idle()
    d.emit(_event(key="k"))
    assert db.get_last_deliveries()["phone"]["status"] == "sent"


# --- critical reminders -------------------------------------------------------------

@pytest.fixture
def sent(monkeypatch):
    events = []
    sources.install(events.append)
    monkeypatch.setitem(cfg._values, "notifications.critical_reminder_hours", 24)
    yield events
    sources.uninstall()


def test_reminds_about_a_current_critical_once_per_interval(sent, monkeypatch):
    nid = db.record_notification(_event("sdb: SMART overall health check FAILED", Severity.CRITICAL,
                                        key="smart_verdict:g1", body="The drive reports that it is failing."),
                                 clock.iso(clock.now() - timedelta(hours=25)), [])
    sources.send_reminders()
    sources.send_reminders()
    [r] = sent
    assert r.title == "sdb: still SMART overall health check FAILED" and r.key is None
    assert r.facts["reminder_of"] == nid and "still current" in r.body
    later = clock.now() + timedelta(hours=25)
    monkeypatch.setattr(clock, "now", lambda: later)
    sources.send_reminders()
    assert len(sent) == 2


def test_no_reminder_once_cleared_or_when_off(sent, monkeypatch):
    old = clock.iso(clock.now() - timedelta(hours=30))
    db.record_notification(_event(severity=Severity.CRITICAL, key="k"), old, [])
    db.record_notification(_event(severity=Severity.INFO, key="k", resolves=True), old, [])
    sources.send_reminders()
    assert sent == []
    db.record_notification(_event(severity=Severity.CRITICAL, key="k2"), old, [])
    monkeypatch.setitem(cfg._values, "notifications.critical_reminder_hours", 0)
    sources.send_reminders()
    assert sent == []


def test_dispatcher_runs_the_periodic_job(run):
    clock, calls = FakeClock(), []
    d = run([], monotonic=clock, periodic=lambda: calls.append(1), period_seconds=600)
    clock.advance(601, d)
    deadline = time.monotonic() + 2
    while not calls and time.monotonic() < deadline:
        time.sleep(0.01)
    assert calls == [1]
