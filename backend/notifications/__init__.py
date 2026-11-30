"""
notifications — telling someone when something about a drive changes.

Sources report Events (model.py) — usually after state.observe() says a
watched condition changed. The Dispatcher stores each one in the
notifications table (the log the UI shows) and delivers it to every Channel
whose filter takes it, retrying failures off the caller's thread.
"""
from notifications.channel import Channel
from notifications.dispatcher import Dispatcher
from notifications.model import Delivery, Event, Notification, Severity
from notifications.state import Observed, observe

__all__ = ["Channel", "Delivery", "Dispatcher", "Event", "Notification", "Observed", "Severity", "observe"]
