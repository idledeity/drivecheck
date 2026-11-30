"""
store.py — the configured channels, in <data dir>/notification_channels.json.

Not in config.yaml: cfg holds scalars and lists of strings, and the file
holds secrets (an SMTP password, a webhook token), so it's written 0600 and
secrets never leave it: the API shows {"set": true} in their place.

Each channel is a dict: id, type, name, enabled, min_severity, kinds (None =
every kind), plus its type's own fields (TYPES). What a channel may run on
this machine is not here: the script's command and the sendmail command are
config-file-only settings (see their channel modules), since anyone signed in
can edit channels and the backend runs as root.
"""
import json
import logging
import os
import re
import tempfile
import threading
import uuid
from pathlib import Path
from urllib.parse import urlparse

from notifications.model import Severity
from notifications.sources import KINDS
from system_utils import paths

logger = logging.getLogger(__name__)

_FILE = "notification_channels.json"
_lock = threading.Lock()

# Per type: its own fields with defaults, and which of them are secret.
TYPES: dict[str, dict] = {
    "log": {"fields": {}, "secrets": set()},
    "script": {"fields": {}, "secrets": set()},
    "email": {
        "fields": {
            "mode": "smtp",             # "smtp" | "sendmail"
            "to": [],                   # recipient addresses
            "from": "",                 # empty: drivecheck@<host name>
            "smtp_host": "",
            "smtp_port": 587,
            "smtp_security": "starttls",  # "starttls" | "tls" | "none"
            "smtp_username": "",
            "smtp_password": None,
        },
        "secrets": {"smtp_password"},
    },
    "webhook": {
        "fields": {
            "preset": "json",           # "json" | "ntfy" | "gotify"
            "url": "",
            "token": None,              # ntfy / json: Authorization: Bearer; gotify: X-Gotify-Key
        },
        "secrets": {"token"},
    },
}

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+$")


class ChannelError(ValueError):
    """A channel's settings don't make sense; the message says which and why."""


def _path() -> Path:
    return paths.data_dir() / _FILE


# --- reading and writing ----------------------------------------------------------

_cache: tuple[float, list[dict]] | None = None


def load() -> list[dict]:
    """Every configured channel, secrets included. Cached until the file changes."""
    global _cache
    path = _path()
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return []
    if _cache is not None and _cache[0] == mtime:
        return [dict(c) for c in _cache[1]]
    try:
        channels = json.loads(path.read_text()).get("channels", [])
    except (OSError, ValueError, AttributeError) as e:
        logger.warning("notification channels file %s is unreadable — no channels: %s", path, e)
        return []
    _cache = (mtime, channels)
    return [dict(c) for c in channels]


def _save(channels: list[dict]) -> None:
    global _cache
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".notification_channels.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"channels": channels}, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        os.unlink(tmp)
        raise
    _cache = None


# --- validation -------------------------------------------------------------------

def _validated(channel: dict) -> dict:
    """channel with every field checked and defaults filled in."""
    ctype = channel.get("type")
    if ctype not in TYPES:
        raise ChannelError(f"type must be one of {', '.join(TYPES)}")
    name = str(channel.get("name") or "").strip()
    if not name or len(name) > 60:
        raise ChannelError("name must be 1–60 characters")
    try:
        Severity.parse(str(channel.get("min_severity", "warning")))
    except ValueError as e:
        raise ChannelError(str(e)) from None
    kinds = channel.get("kinds")
    if kinds is not None:
        if not isinstance(kinds, list) or not set(kinds) <= set(KINDS):
            raise ChannelError(f"kinds must be null (every kind) or a list of: {', '.join(KINDS)}")
    out = {
        "id": channel["id"], "type": ctype, "name": name,
        "enabled": bool(channel.get("enabled", True)),
        "min_severity": str(channel.get("min_severity", "warning")).lower(),
        "kinds": kinds,
    }
    for field, default in TYPES[ctype]["fields"].items():
        out[field] = channel.get(field, default)
    if ctype == "email":
        _check_email(out)
    elif ctype == "webhook":
        _check_webhook(out)
    return out


def _check_email(c: dict) -> None:
    if c["mode"] not in ("smtp", "sendmail"):
        raise ChannelError("mode must be smtp or sendmail")
    if isinstance(c["to"], str):
        c["to"] = [a.strip() for a in c["to"].split(",") if a.strip()]
    if not c["to"] or not all(isinstance(a, str) and _EMAIL.match(a) for a in c["to"]):
        raise ChannelError("to must list at least one email address")
    if c["from"] and not _EMAIL.match(c["from"]):
        raise ChannelError("from must be an email address, or empty")
    if c["mode"] == "smtp":
        if not str(c["smtp_host"]).strip():
            raise ChannelError("smtp_host is needed for SMTP")
        if c["smtp_security"] not in ("starttls", "tls", "none"):
            raise ChannelError("smtp_security must be starttls, tls or none")
        try:
            c["smtp_port"] = int(c["smtp_port"])
        except (TypeError, ValueError):
            raise ChannelError("smtp_port must be a number") from None
        if not 1 <= c["smtp_port"] <= 65535:
            raise ChannelError("smtp_port must be 1–65535")


def _check_webhook(c: dict) -> None:
    if c["preset"] not in ("json", "ntfy", "gotify"):
        raise ChannelError("preset must be json, ntfy or gotify")
    url = urlparse(str(c["url"]))
    if url.scheme not in ("http", "https") or not url.netloc:
        raise ChannelError("url must be an http:// or https:// address")
    if c["preset"] == "ntfy" and url.path.strip("/") == "":
        raise ChannelError("an ntfy url names its topic, e.g. https://ntfy.sh/my-drives")


# --- the API's view ---------------------------------------------------------------

def redact(channel: dict) -> dict:
    """A channel as the API shows it: each secret only as whether it's set."""
    secrets = TYPES.get(channel.get("type"), {}).get("secrets", set())
    return {k: ({"set": bool(v)} if k in secrets else v) for k, v in channel.items()}


def _merge_secrets(new: dict, old: dict | None) -> dict:
    """A secret left out or sent as null keeps its stored value; "" clears it."""
    if new.get("type") not in TYPES:
        return new  # _validated refuses it
    for field in TYPES[new["type"]]["secrets"]:
        value = new.get(field)
        if value is None or isinstance(value, dict):
            new[field] = old.get(field) if old else None
        elif value == "":
            new[field] = None
    return new


def create(fields: dict) -> dict:
    with _lock:
        channels = load()
        channel = _validated(_merge_secrets({**fields, "id": uuid.uuid4().hex[:12]}, None))
        _save([*channels, channel])
    logger.info("notification channel added: %s (%s)", channel["name"], channel["type"])
    return channel


def update(channel_id: str, fields: dict) -> dict | None:
    """Change a channel's settings (type stays). None if no such channel."""
    with _lock:
        channels = load()
        old = next((c for c in channels if c["id"] == channel_id), None)
        if old is None:
            return None
        merged = {**old, **fields, "id": channel_id, "type": old["type"]}
        channel = _validated(_merge_secrets(merged, old))
        _save([channel if c["id"] == channel_id else c for c in channels])
    logger.info("notification channel changed: %s", channel["name"])
    return channel


def delete(channel_id: str) -> bool:
    with _lock:
        channels = load()
        kept = [c for c in channels if c["id"] != channel_id]
        if len(kept) == len(channels):
            return False
        _save(kept)
    logger.info("notification channel removed: %s", channel_id)
    return True
