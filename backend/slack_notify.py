"""Post a Slack message when a Liberty test ends.

The team runs every Liberty machine through a Liberty test (normally 100
cycles) before it ships, and nobody stands at the cell to watch it finish. The
message goes through connectBot's notification bridge on the office network
(`POST <url>/internal/slack/notify`, header `X-Connectbot-Token`), which posts
to the channel connectBot maps the webhook key to (`equipment` by default).

Off unless WELDFLEX_SLACK_BRIDGE_URL and WELDFLEX_SLACK_BRIDGE_TOKEN are both
set. The post runs on its own thread and never raises: a missing Slack message
must never hold up or break the end of a run.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import urllib.error
import urllib.request
from datetime import datetime
from statistics import mean

log = logging.getLogger(__name__)

TIMEOUT_S = 8.0

_STATUS_TEXT = {
    "completed": (":white_check_mark:", "passed"),
    "stopped": (":octagonal_sign:", "was stopped"),
    "error": (":x:", "faulted"),
    "interrupted": (":warning:", "was interrupted"),
}


def _config() -> tuple[str, str, str] | None:
    url = os.getenv("WELDFLEX_SLACK_BRIDGE_URL", "").strip().rstrip("/")
    token = os.getenv("WELDFLEX_SLACK_BRIDGE_TOKEN", "").strip()
    key = os.getenv("WELDFLEX_SLACK_WEBHOOK_KEY", "equipment").strip() or "equipment"
    if not url or not token:
        return None
    return url, token, key


def _duration(started: str | None, ended: str | None) -> str | None:
    try:
        seconds = (datetime.fromisoformat(ended) - datetime.fromisoformat(started)).total_seconds()
    except (TypeError, ValueError):
        return None
    if seconds < 0:
        return None
    minutes, sec = divmod(int(round(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m {sec:02d}s"


def liberty_message(record: dict) -> str:
    """The Slack text for one finished Liberty run record."""
    status = str(record.get("status") or "")
    emoji, verb = _STATUS_TEXT.get(status, (":grey_question:", f"ended ({status or 'unknown'})"))
    mode = "Live" if record.get("arm_mode") == "live" else "Dry"
    done = int(record.get("cycles_done") or 0)
    target = int(record.get("cycles_target") or 0)
    lines = [f"{emoji} *Liberty test {verb}*: {done}/{target} cycles ({mode})"]

    details = []
    duration = _duration(record.get("started_at"), record.get("ended_at"))
    if duration:
        details.append(f"Ran {duration}")
    times = [float(t) for t in record.get("cycle_times") or []]
    if times:
        details.append(f"cycle {min(times):.1f} / {mean(times):.1f} / {max(times):.1f} s (min/avg/max)")
    if details:
        lines.append(" • ".join(details))
    if record.get("error"):
        lines.append(f"Error: {record['error']}")
    return "\n".join(lines)


def _post(url: str, token: str, key: str, text: str, run_id: str | None) -> None:
    body = json.dumps({"webhook_key": key, "payload": {"text": text}}).encode("utf-8")
    req = urllib.request.Request(
        f"{url}/internal/slack/notify", data=body, method="POST",
        headers={"Content-Type": "application/json", "X-Connectbot-Token": token},
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            log.info("slack notify sent run_id=%s http=%s", run_id, resp.status)
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:200].decode("utf-8", "replace")
        log.warning("slack notify refused run_id=%s http=%s %s", run_id, exc.code, detail)
    except Exception as exc:  # noqa: BLE001 - logged; Slack is best-effort
        log.warning("slack notify failed run_id=%s: %s", run_id, exc)


def notify_liberty_finished(record: dict) -> threading.Thread | None:
    """Post the run's result in the background. Returns the thread, or None
    when the bridge isn't configured or the record isn't a Liberty run."""
    if record.get("kind") != "liberty_test":
        return None
    config = _config()
    if config is None:
        return None
    url, token, key = config
    thread = threading.Thread(
        target=_post, args=(url, token, key, liberty_message(record), record.get("run_id")),
        daemon=True, name="slack-notify",
    )
    thread.start()
    return thread
