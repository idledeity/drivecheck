"""
webhook_channel.py — notifications as an HTTP POST.

Presets:
  json    the notification as GET /api/notifications gives it, plus "text"
          and "link"; for Home Assistant, n8n, Node-RED, your own endpoint.
          A token goes in Authorization: Bearer.
  ntfy    ntfy's JSON publish: POST to the server's root with the topic in
          the body (so titles keep their UTF-8). The url is the topic's,
          e.g. https://ntfy.sh/my-drives; a token goes in Authorization: Bearer.
  gotify  POST <server>/message with the app token in X-Gotify-Key.
Severity maps to each service's priority, so phones can ring for critical.
"""
import json
import urllib.error
import urllib.request
from urllib.parse import urlsplit, urlunsplit

from notifications import format, history
from notifications.channel import Channel
from notifications.model import Notification, Severity

TIMEOUT_SECONDS = 15

# ntfy priorities 1–5 (3 default); Gotify 0–10 (Android: 8+ pops up loudly).
_NTFY_PRIORITY = {Severity.INFO: 2, Severity.NOTICE: 3, Severity.WARNING: 4, Severity.CRITICAL: 5}
_NTFY_TAGS = {Severity.INFO: ["information_source"], Severity.NOTICE: ["white_check_mark"],
              Severity.WARNING: ["warning"], Severity.CRITICAL: ["rotating_light"]}
_GOTIFY_PRIORITY = {Severity.INFO: 2, Severity.NOTICE: 4, Severity.WARNING: 6, Severity.CRITICAL: 8}


def request_for(config: dict, notification: Notification) -> urllib.request.Request:
    """The POST a preset makes (separate from sending, for tests)."""
    preset, url, token = config["preset"], config["url"], config.get("token")
    headers = {"Content-Type": "application/json", "User-Agent": "DriveCheck"}
    link = format.link()
    if preset == "ntfy":
        parts = urlsplit(url)
        topic = parts.path.strip("/").split("/")[-1]
        base = urlunsplit((parts.scheme, parts.netloc, "/".join(parts.path.strip("/").split("/")[:-1]), "", ""))
        body = {"topic": topic, "title": notification.title, "message": format.text(notification),
                "priority": _NTFY_PRIORITY[notification.severity], "tags": _NTFY_TAGS[notification.severity]}
        if link:
            body["click"] = link
        url = base.rstrip("/") + "/"
        if token:
            headers["Authorization"] = f"Bearer {token}"
    elif preset == "gotify":
        body = {"title": notification.title, "message": format.text(notification),
                "priority": _GOTIFY_PRIORITY[notification.severity]}
        if link:
            body["extras"] = {"client::notification": {"click": {"url": link}}}
        url = url.rstrip("/") + "/message"
        if token:
            headers["X-Gotify-Key"] = token
    else:
        body = {**history.to_dict(notification), "text": format.text(notification), "link": link}
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")


class WebhookChannel(Channel):
    def __init__(self, config: dict, **kw):
        super().__init__(**kw)
        self.config = config

    def send(self, notification: Notification) -> None:
        req = request_for(self.config, notification)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
                resp.read(1024)
        except urllib.error.HTTPError as e:
            detail = e.read(300).decode(errors="replace").strip()
            raise RuntimeError(f"{req.full_url} answered {e.code} {e.reason}" + (f": {detail}" if detail else "")) from None
        except urllib.error.URLError as e:
            raise RuntimeError(f"couldn't reach {req.full_url}: {e.reason}") from None
        except TimeoutError:
            raise RuntimeError(f"{req.full_url} didn't answer within {TIMEOUT_SECONDS} s") from None
