"""The Liberty-test Slack message: what it says, and that it is posted only
when configured, to connectBot's bridge, without ever raising."""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import slack_notify  # noqa: E402

RECORD = {
    "run_id": "r1", "kind": "liberty_test", "status": "completed", "arm_mode": "live",
    "cycles_done": 100, "cycles_target": 100, "error": None,
    "started_at": "2026-12-04T10:00:00+00:00", "ended_at": "2026-12-04T11:05:30+00:00",
    "cycle_times": [38.0, 39.0, 40.0],
}


def test_message_for_a_passed_live_run_is_one_short_line():
    text = slack_notify.liberty_message(RECORD)
    assert text == ":white_check_mark: Liberty test *PASSED* 100/100 (Live)"


def test_message_for_a_failed_dry_run_carries_the_error_cut_short():
    long_error = "Lua upload of liberty_test.lua failed (code -1): " + "x" * 300
    text = slack_notify.liberty_message(
        {**RECORD, "status": "error", "arm_mode": "dry", "cycles_done": 37, "error": long_error})
    assert text.startswith(":x: Liberty test *FAILED* 37/100 (Dry) — Lua upload")
    assert "\n" not in text
    assert len(text) < 140


def test_a_stopped_run_says_where_it_stopped():
    text = slack_notify.liberty_message(
        {**RECORD, "status": "stopped", "cycles_done": 97,
         "error": "Program ended after 97 of 100 cycles"})
    assert text.startswith(":octagonal_sign: Liberty test *STOPPED* 97/100 (Live)")


def test_off_without_url_or_token(monkeypatch):
    monkeypatch.delenv("WELDFLEX_SLACK_BRIDGE_URL", raising=False)
    monkeypatch.setenv("WELDFLEX_SLACK_BRIDGE_TOKEN", "t")
    assert slack_notify.notify_liberty_finished(RECORD) is None


def test_part_runs_are_not_posted(monkeypatch):
    monkeypatch.setenv("WELDFLEX_SLACK_BRIDGE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("WELDFLEX_SLACK_BRIDGE_TOKEN", "t")
    assert slack_notify.notify_liberty_finished({**RECORD, "kind": "part"}) is None


def _bridge(status=200):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, self.headers.get("X-Connectbot-Token"), json.loads(body)))
            self.send_response(status)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, received


def test_posts_to_the_bridge_with_token_and_key(monkeypatch):
    server, received = _bridge()
    try:
        monkeypatch.setenv("WELDFLEX_SLACK_BRIDGE_URL", f"http://127.0.0.1:{server.server_port}/")
        monkeypatch.setenv("WELDFLEX_SLACK_BRIDGE_TOKEN", "secret")
        monkeypatch.delenv("WELDFLEX_SLACK_WEBHOOK_KEY", raising=False)
        thread = slack_notify.notify_liberty_finished(RECORD)
        thread.join(5)
    finally:
        server.shutdown()
    path, token, body = received[0]
    assert path == "/internal/slack/notify"
    assert token == "secret"
    assert body["webhook_key"] == "equipment"
    assert "PASSED" in body["payload"]["text"]


def test_a_refused_or_dead_bridge_never_raises(monkeypatch):
    server, _ = _bridge(status=401)
    try:
        monkeypatch.setenv("WELDFLEX_SLACK_BRIDGE_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("WELDFLEX_SLACK_BRIDGE_TOKEN", "wrong")
        slack_notify.notify_liberty_finished(RECORD).join(5)
    finally:
        server.shutdown()
    monkeypatch.setenv("WELDFLEX_SLACK_BRIDGE_URL", "http://127.0.0.1:9")
    slack_notify.notify_liberty_finished(RECORD).join(10)
