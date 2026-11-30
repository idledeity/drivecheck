"""
script_channel.py — notifications to a program of your own.

The command is notifications.script_command, settable only in the config
file: the backend runs as root, so a command set from a browser session
would be remote code execution. Channels of this type only choose what to
send it. It runs without a shell; the notification goes in as JSON on stdin
(as GET /api/notifications gives it, plus "text" and "link"), and the main
fields as DRIVECHECK_* environment variables. A non-zero exit fails the
delivery with the end of its stderr, so it's retried.
"""
import json
import os
import shlex
import subprocess

from notifications import format, history
from notifications.channel import Channel
from notifications.model import Notification
from settings import cfg

TIMEOUT_SECONDS = 30

cfg.register("notifications.script_command",
    default="", type="str", label="Notification script",
    section="Notifications", description="A program to run for each notification a script channel takes.",
    tooltip="Runs as the DriveCheck backend's user (often root), without a shell; split like a shell "
            "would. Gets the notification as JSON on stdin and DRIVECHECK_SEVERITY, DRIVECHECK_KIND, "
            "DRIVECHECK_TITLE, DRIVECHECK_DRIVE (drive guid) in its environment. Only settable in the "
            "config file.",
    file_only=True, restart_required=False,
)


class ScriptChannel(Channel):
    def send(self, notification: Notification) -> None:
        command = shlex.split(cfg.get("notifications.script_command") or "")
        if not command:
            raise RuntimeError("no script set: add notifications.script_command to the config file")
        payload = {**history.to_dict(notification), "text": format.text(notification), "link": format.link()}
        env = {
            **os.environ,
            "DRIVECHECK_SEVERITY": notification.severity.label,
            "DRIVECHECK_KIND": notification.kind,
            "DRIVECHECK_TITLE": notification.title,
            "DRIVECHECK_DRIVE": notification.drive_guid or "",
        }
        try:
            result = subprocess.run(command, input=json.dumps(payload), text=True, env=env,
                                    capture_output=True, timeout=TIMEOUT_SECONDS)
        except FileNotFoundError:
            raise RuntimeError(f"script not found: {command[0]}") from None
        except PermissionError:
            raise RuntimeError(f"script isn't executable: {command[0]}") from None
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"script didn't finish within {TIMEOUT_SECONDS} s") from None
        if result.returncode != 0:
            tail = (result.stderr or "").strip()[-300:]
            raise RuntimeError(f"script exited with {result.returncode}" + (f": {tail}" if tail else ""))
