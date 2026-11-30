"""
channels — where notifications can go, built from the stored settings (store.py).

active() is what the Dispatcher asks for on every emit and delivery: the
enabled channels, rebuilt from the file when it changes. send_test() sends
format.sample() to one channel right away and says how it went.
"""
from notifications.channel import Channel
from notifications.channels import store
from notifications.channels.email_channel import EmailChannel
from notifications.channels.log_channel import LogChannel
from notifications.channels.script_channel import ScriptChannel
from notifications.channels.webhook_channel import WebhookChannel
from notifications.format import sample
from notifications.model import Severity

_CLASSES = {"log": LogChannel, "script": ScriptChannel, "email": EmailChannel, "webhook": WebhookChannel}


def build(config: dict) -> Channel:
    """The Channel a stored channel's settings describe."""
    cls = _CLASSES[config["type"]]
    common = {"channel_id": config["id"], "name": config["name"],
              "min_severity": Severity.parse(config["min_severity"]),
              "kinds": set(config["kinds"]) if config["kinds"] is not None else None}
    if cls in (EmailChannel, WebhookChannel):
        return cls(config, **common)
    return cls(**common)


def active() -> list[Channel]:
    """Every enabled channel."""
    return [build(c) for c in store.load() if c.get("enabled", True) and c.get("type") in _CLASSES]


def send_test(channel_id: str) -> str | None:
    """Send the sample notification to one channel, enabled or not. Returns
    None on success, else the error. KeyError if there's no such channel."""
    config = next((c for c in store.load() if c["id"] == channel_id), None)
    if config is None:
        raise KeyError(channel_id)
    try:
        build(config).send(sample())
    except Exception as e:
        return str(e) or type(e).__name__
    return None
