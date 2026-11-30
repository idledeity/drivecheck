import json
import os
import socketserver
import stat
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from database import db
from notifications import Dispatcher, Event, Severity, channels, history
from notifications.channels import store
from notifications.channels.email_channel import EmailChannel
from notifications.channels.log_channel import LogChannel
from notifications.channels.webhook_channel import request_for
from notifications.format import sample
from settings import cfg


@pytest.fixture(autouse=True)
def _init_db(isolated_data_dir):
    db.init()
    store._cache = None


@pytest.fixture
def setting(monkeypatch):
    """Set a cfg value for one test without writing the config file."""
    def set_(key, value):
        monkeypatch.setitem(cfg._values, key, value)
    return set_


def _webhook(**kw):
    return {"type": "webhook", "name": "Phone", "preset": "json", "url": "http://127.0.0.1:1/hook", **kw}


# --- store ------------------------------------------------------------------------

def test_create_fills_defaults_and_writes_a_private_file(isolated_data_dir):
    c = store.create(_webhook(token="s3cret"))
    assert (c["enabled"], c["min_severity"], c["kinds"]) == (True, "warning", None)
    mode = stat.S_IMODE(os.stat(isolated_data_dir / "notification_channels.json").st_mode)
    assert mode == 0o600
    assert store.load() == [c]


def test_secrets_are_redacted_kept_and_cleared():
    c = store.create(_webhook(token="s3cret"))
    assert store.redact(c)["token"] == {"set": True}
    assert store.update(c["id"], {"name": "Phone 2"})["token"] == "s3cret"           # left out: kept
    assert store.update(c["id"], {"token": {"set": True}})["token"] == "s3cret"      # echoed back: kept
    assert store.update(c["id"], {"token": "new"})["token"] == "new"
    assert store.update(c["id"], {"token": ""})["token"] is None


@pytest.mark.parametrize("fields, message", [
    ({"type": "carrier pigeon"}, "type must be one of"),
    ({"name": ""}, "name must be"),
    ({"min_severity": "loud"}, "unknown severity"),
    ({"kinds": ["health", "gossip"]}, "kinds must be"),
    ({"url": "ftp://x/y"}, "url must be"),
    ({"preset": "ntfy", "url": "https://ntfy.sh/"}, "names its topic"),
])
def test_bad_settings_are_refused(fields, message):
    with pytest.raises(store.ChannelError, match=message):
        store.create(_webhook(**fields))


def test_email_settings_are_checked():
    with pytest.raises(store.ChannelError, match="at least one email"):
        store.create({"type": "email", "name": "Mail", "mode": "sendmail", "to": []})
    with pytest.raises(store.ChannelError, match="smtp_host"):
        store.create({"type": "email", "name": "Mail", "mode": "smtp", "to": ["me@example.com"]})
    c = store.create({"type": "email", "name": "Mail", "mode": "sendmail", "to": "a@example.com, b@example.com"})
    assert c["to"] == ["a@example.com", "b@example.com"]


def test_type_never_changes_and_unknown_ids_are_none():
    c = store.create(_webhook())
    assert store.update(c["id"], {"type": "log"})["type"] == "webhook"
    assert store.update("nope", {}) is None
    assert store.delete(c["id"]) and not store.delete(c["id"])


def test_an_unreadable_file_means_no_channels(isolated_data_dir):
    (isolated_data_dir / "notification_channels.json").write_text("{nope")
    assert store.load() == []


def test_active_leaves_out_disabled_channels():
    on = store.create(_webhook(name="On"))
    store.create(_webhook(name="Off", enabled=False))
    built = channels.active()
    assert [c.id for c in built] == [on["id"]]
    assert built[0].min_severity == Severity.WARNING


# --- webhook ---------------------------------------------------------------------

class _Hook(BaseHTTPRequestHandler):
    status = 200
    received: list = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).received.append((self.path, dict(self.headers), json.loads(body)))
        self.send_response(type(self).status)
        self.end_headers()
        self.wfile.write(b"nope" if type(self).status >= 400 else b"ok")

    def log_message(self, *args):
        pass


@pytest.fixture
def hook():
    _Hook.received, _Hook.status = [], 200
    server = HTTPServer(("127.0.0.1", 0), _Hook)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", _Hook
    server.shutdown()
    server.server_close()


def test_ntfy_publishes_json_to_the_server_root(setting):
    setting("notifications.public_url", "https://nas:4343")
    req = request_for({"preset": "ntfy", "url": "https://ntfy.example/sub/my-drives", "token": "tk"}, sample())
    body = json.loads(req.data)
    assert req.full_url == "https://ntfy.example/sub/"
    assert (body["topic"], body["priority"], body["click"]) == ("my-drives", 2, "https://nas:4343")
    assert body["title"] == "Test notification" and "Open DriveCheck: https://nas:4343" in body["message"]
    assert req.get_header("Authorization") == "Bearer tk"


def test_gotify_posts_to_message_with_its_key():
    req = request_for({"preset": "gotify", "url": "https://gotify.example/", "token": "app"}, sample())
    assert req.full_url == "https://gotify.example/message"
    assert req.get_header("X-gotify-key") == "app"
    assert json.loads(req.data)["priority"] == 2


def test_json_webhook_sends_the_notification(hook):
    url, handler = hook
    c = store.create(_webhook(url=f"{url}/hook", token="tk"))
    assert channels.send_test(c["id"]) is None
    path, headers, body = handler.received[0]
    assert path == "/hook" and headers["Authorization"] == "Bearer tk"
    assert body["title"] == "Test notification" and body["severity"] == "info" and "text" in body


def test_an_error_status_fails_with_the_reply(hook):
    url, handler = hook
    handler.status = 403
    c = store.create(_webhook(url=f"{url}/hook"))
    error = channels.send_test(c["id"])
    assert "403" in error and "nope" in error


def test_unreachable_fails_cleanly():
    c = store.create(_webhook(url="http://127.0.0.1:1/hook"))
    assert "couldn't reach" in channels.send_test(c["id"])


def test_send_test_on_an_unknown_channel():
    with pytest.raises(KeyError):
        channels.send_test("nope")


def test_dispatcher_delivers_through_a_real_channel(hook):
    url, handler = hook
    store.create(_webhook(url=f"{url}/hook", min_severity="notice"))
    d = Dispatcher(channels=channels.active)
    d.start()
    try:
        nid = d.emit(Event(kind="task", severity=Severity.NOTICE, title="Long test finished"))
        assert d.wait_idle()
    finally:
        d.stop()
    assert handler.received[0][2]["id"] == nid
    assert history.get(nid).deliveries[0].status == "sent"


# --- email -----------------------------------------------------------------------

class _Smtp(socketserver.StreamRequestHandler):
    """Just enough SMTP to accept one message."""
    messages: list = []

    def handle(self):
        self.wfile.write(b"220 test ESMTP\r\n")
        data, rcpt = None, []
        while line := self.rfile.readline():
            cmd = line.decode().strip()
            if data is not None:
                if cmd == ".":
                    type(self).messages.append((rcpt, b"".join(data).decode()))
                    data = None
                    self.wfile.write(b"250 queued\r\n")
                else:
                    data.append(line)
                continue
            verb = cmd.split(" ")[0].upper()
            if verb in ("EHLO", "HELO"):
                self.wfile.write(b"250 test\r\n")
            elif verb == "RCPT":
                rcpt.append(cmd)
                self.wfile.write(b"250 ok\r\n")
            elif verb == "DATA":
                data = []
                self.wfile.write(b"354 go\r\n")
            elif verb == "QUIT":
                self.wfile.write(b"221 bye\r\n")
                return
            else:
                self.wfile.write(b"250 ok\r\n")


@pytest.fixture
def smtp_server():
    _Smtp.messages = []
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Smtp)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], _Smtp
    server.shutdown()
    server.server_close()


def test_smtp_sends_the_message(smtp_server):
    port, handler = smtp_server
    c = store.create({"type": "email", "name": "Mail", "mode": "smtp", "to": ["me@example.com"],
                      "from": "dc@example.com", "smtp_host": "127.0.0.1", "smtp_port": port,
                      "smtp_security": "none"})
    assert channels.send_test(c["id"]) is None
    [(rcpt, message)] = handler.messages
    assert [r.lower() for r in rcpt] == ["rcpt to:<me@example.com>"]
    assert "Subject: [DriveCheck] INFO: Test notification" in message
    assert "X-DriveCheck-Severity: info" in message


def test_starttls_against_a_server_without_it_says_so(smtp_server):
    port, _ = smtp_server
    c = store.create({"type": "email", "name": "Mail", "mode": "smtp", "to": ["me@example.com"],
                      "smtp_host": "127.0.0.1", "smtp_port": port, "smtp_security": "starttls"})
    assert "doesn't offer STARTTLS" in channels.send_test(c["id"])


def _stub(tmp_path, name, body):
    path = tmp_path / name
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o755)
    return path


def test_sendmail_pipes_the_message(tmp_path, setting):
    out = tmp_path / "mail.txt"
    stub = _stub(tmp_path, "sendmail", f"import sys; open({str(out)!r}, 'w').write(' '.join(sys.argv[1:]) + '\\n' + sys.stdin.read())")
    setting("notifications.sendmail_command", f"{stub} -t -oi")
    c = store.create({"type": "email", "name": "Mail", "mode": "sendmail", "to": ["root@localhost"]})
    assert channels.send_test(c["id"]) is None
    args, message = out.read_text().split("\n", 1)
    assert args == "-t -oi" and "To: root@localhost" in message


def test_sendmail_missing_says_what_to_do(setting):
    setting("notifications.sendmail_command", "/nonexistent/sendmail -t")
    c = store.create({"type": "email", "name": "Mail", "mode": "sendmail", "to": ["root@localhost"]})
    assert "install a mail system, or use SMTP" in channels.send_test(c["id"])


def test_email_from_defaults_to_the_host():
    ch = EmailChannel({"mode": "sendmail", "to": ["a@b.c"], "from": ""}, channel_id="x", name="x")
    assert ch.message(sample())["From"].startswith("DriveCheck <drivecheck@")


# --- script ----------------------------------------------------------------------

def test_script_gets_json_and_environment(tmp_path, setting):
    out = tmp_path / "got.json"
    stub = _stub(tmp_path, "notify", "import json, os, sys\n"
                 f"d = json.load(sys.stdin); d['env'] = os.environ['DRIVECHECK_SEVERITY']\n"
                 f"json.dump(d, open({str(out)!r}, 'w'))")
    setting("notifications.script_command", str(stub))
    c = store.create({"type": "script", "name": "My script", "min_severity": "info"})
    assert channels.send_test(c["id"]) is None
    got = json.loads(out.read_text())
    assert got["title"] == "Test notification" and got["env"] == "info" and "text" in got


def test_script_failure_carries_stderr(tmp_path, setting):
    stub = _stub(tmp_path, "notify", "import sys; sys.stderr.write('token expired'); sys.exit(3)")
    setting("notifications.script_command", str(stub))
    c = store.create({"type": "script", "name": "My script"})
    assert channels.send_test(c["id"]) == "script exited with 3: token expired"


def test_no_script_configured(setting):
    setting("notifications.script_command", "")
    c = store.create({"type": "script", "name": "My script"})
    assert "notifications.script_command" in channels.send_test(c["id"])


def test_the_script_command_is_config_file_only():
    assert cfg._props["notifications.script_command"].file_only
    assert cfg._props["notifications.sendmail_command"].file_only


# --- log -------------------------------------------------------------------------

def test_log_uses_the_matching_priority(monkeypatch):
    import syslog
    lines = []
    monkeypatch.setattr(syslog, "openlog", lambda *a: None)
    monkeypatch.setattr(syslog, "syslog", lambda prio, msg: lines.append((prio, msg)))
    n = sample()
    LogChannel("log", "Log").send(n)
    assert lines[0][0] == syslog.LOG_INFO and lines[0][1].startswith("Test notification | ")
