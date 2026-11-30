import threading

import pytest

from database import db
from notifications import Channel, Dispatcher, Event, Severity
from notifications import history


@pytest.fixture(autouse=True)
def _init_db(isolated_data_dir):
    db.init()


class FakeChannel(Channel):
    def __init__(self, channel_id="fake", fail_times=0, **kw):
        super().__init__(channel_id, channel_id, **kw)
        self.fail_times = fail_times
        self.sent = []

    def send(self, notification):
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("connection refused")
        self.sent.append(notification)


class FakeClock:
    """A monotonic clock the test moves, so retries don't wait for real."""
    def __init__(self):
        self.t = 0.0
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            return self.t

    def advance(self, seconds, dispatcher):
        with self.lock:
            self.t += seconds
        with dispatcher._cond:
            dispatcher._cond.notify_all()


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


def _event(**kw):
    return Event(**{"kind": "health", "severity": Severity.WARNING, "title": "sdb: health Aging", **kw})


def test_emit_stores_and_delivers(run):
    channel = FakeChannel()
    d = run([channel])
    nid = d.emit(_event(drive_guid="g1", key="health_band:g1", facts={"score": 88}))
    assert d.wait_idle()
    assert [n.id for n in channel.sent] == [nid]
    stored = history.get(nid)
    assert stored.facts == {"score": 88}
    assert stored.open
    assert [(x.channel_id, x.status, x.attempts) for x in stored.deliveries] == [("fake", "sent", 1)]


def test_channel_filters_decide_the_deliveries(run):
    loud = FakeChannel("loud", min_severity=Severity.INFO)
    quiet = FakeChannel("quiet", min_severity=Severity.CRITICAL)
    tasks_only = FakeChannel("tasks", min_severity=Severity.INFO, kinds={"task"})
    d = run([loud, quiet, tasks_only])
    nid = d.emit(_event())
    assert d.wait_idle()
    assert [x.channel_id for x in history.get(nid).deliveries] == ["loud"]
    assert not quiet.sent and not tasks_only.sent


def test_logged_even_without_channels(run):
    d = run([])
    nid = d.emit(_event())
    assert history.get(nid).deliveries == ()


def test_failure_is_retried_then_sent(run):
    clock = FakeClock()
    channel = FakeChannel(fail_times=1)
    d = run([channel], retry_delays=(30.0,), monotonic=clock)
    nid = d.emit(_event())
    assert d.wait_idle()
    delivery = history.get(nid).deliveries[0]
    assert (delivery.status, delivery.attempts, delivery.error) == ("pending", 1, "connection refused")
    clock.advance(30, d)
    assert d.wait_idle()
    delivery = history.get(nid).deliveries[0]
    assert (delivery.status, delivery.attempts, delivery.error) == ("sent", 2, None)


def test_gives_up_after_the_last_retry(run):
    clock = FakeClock()
    channel = FakeChannel(fail_times=5)
    d = run([channel], retry_delays=(1.0, 1.0), monotonic=clock)
    nid = d.emit(_event())
    for _ in range(3):
        assert d.wait_idle()
        clock.advance(1, d)
    assert d.wait_idle()
    delivery = history.get(nid).deliveries[0]
    assert (delivery.status, delivery.attempts) == ("failed", 3)
    assert not channel.sent


def test_pending_deliveries_resume_after_a_restart(run):
    stopped = Dispatcher(channels=lambda: [FakeChannel()])  # never started: as if the process died
    nid = stopped.emit(_event())
    channel = FakeChannel()
    d = run([channel])
    assert d.wait_idle()
    assert [n.id for n in channel.sent] == [nid]


def test_removed_channel_fails_its_delivery(run):
    stopped = Dispatcher(channels=lambda: [FakeChannel("gone")])
    nid = stopped.emit(_event())
    d = run([])
    assert d.wait_idle()
    delivery = history.get(nid).deliveries[0]
    assert (delivery.status, delivery.error) == ("failed", "channel no longer configured")


def test_a_later_event_with_the_same_key_closes_the_earlier_one(run):
    d = run([])
    first = d.emit(_event(key="health_band:g1"))
    other = d.emit(_event(key="health_band:g2"))
    cleared = d.emit(_event(key="health_band:g1", severity=Severity.INFO, title="sdb: health Healthy", resolves=True))
    assert not history.get(first).open and history.get(first).resolved_at is not None
    assert history.get(other).open
    assert not history.get(cleared).open  # says the condition cleared: nothing left open


def test_keyless_events_are_never_open(run):
    d = run([])
    assert not history.get(d.emit(_event(kind="task", severity=Severity.NOTICE, title="Long test finished"))).open
