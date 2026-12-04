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

log = logging.getLogger(__name__)

TIMEOUT_S = 8.0

_STATUS_TEXT = {
    "completed": (":white_check_mark:", "PASSED"),
    "stopped": (":octagonal_sign:", "STOPPED"),
    "error": (":x:", "FAILED"),
    "interrupted": (":warning:", "INTERRUPTED"),
}
# A fault or upload error can run to a few hundred characters; Slack gets the start.
ERROR_MAX_CHARS = 80


def _config() -> tuple[str, str, str] | None:
    url = os.getenv("WELDFLEX_SLACK_BRIDGE_URL", "").strip().rstrip("/")
    token = os.getenv("WELDFLEX_SLACK_BRIDGE_TOKEN", "").strip()
    key = os.getenv("WELDFLEX_SLACK_WEBHOOK_KEY", "equipment").strip() or "equipment"
    if not url or not token:
        return None
    return url, token, key


def liberty_message(record: dict) -> str:
    """One short line for a finished Liberty run, e.g.
    ":white_check_mark: Liberty test PASSED 100/100 (Live)"."""
    status = str(record.get("status") or "")
    emoji, word = _STATUS_TEXT.get(status, (":grey_question:", status.upper() or "ENDED"))
    mode = "Live" if record.get("arm_mode") == "live" else "Dry"
    done = int(record.get("cycles_done") or 0)
    target = int(record.get("cycles_target") or 0)
    text = f"{emoji} Liberty test *{word}* {done}/{target} ({mode})"
    error = str(record.get("error") or "").strip()
    if error and status != "completed":
        if len(error) > ERROR_MAX_CHARS:
            error = error[:ERROR_MAX_CHARS - 1].rstrip() + "…"
        text += f" — {error}"
    return text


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
