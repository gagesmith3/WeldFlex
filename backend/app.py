import atexit
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

from flask import Flask, Response, jsonify, make_response, redirect, render_template, request, stream_with_context
from markupsafe import Markup
import fault_codes
import frame_8083 as f8
from job_manager import JobError, JobManager
from lua_builder import (
    ARM_MODES,
    GATE_MODES,
    IO_MONITOR_DEFAULT_MS,
    IO_MONITOR_PATH,
    IO_MONITOR_PROGRAM_NAME,
    WELD_PATH,
    WELD_PROGRAM_NAME,
    build_io_monitor_lua,
    check_travel_heights,
    default_dsc_calibration,
    format_number,
    strip_lua_comments,
    _parse_pressure,
    STUD_RELOAD_MS_DEFAULT,
    STUD_RELOAD_MS_MAX,
    STUD_RELOAD_MS_MIN,
)
import part_origin
import base_keepout
import point_moves
import liberty_test
import slack_notify
import weld_tuning
import wifi
from robot_service import STATE_MAP as ROBOT_STATE_MAP, WeldFlexRobotService

# stderr, which systemd hands to journald. The unit already sets PYTHONUNBUFFERED=1,
# so `journalctl -u weldflex-backend -f` shows the trail live.
logging.basicConfig(
    level=os.getenv("WELDFLEX_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)-7s %(name)s %(message)s",
    stream=sys.stderr,
)
log = logging.getLogger("weldflex.app")

app = Flask(__name__, template_folder="templates", static_folder="static")
_force_stream_slots = threading.BoundedSemaphore(4)

ROBOT_IP = os.getenv("WELDFLEX_ROBOT_IP", "192.168.58.2")
KIOSK_MODE = os.getenv("WELDFLEX_KIOSK", "0") == "1"
PORT = int(os.getenv("PORT", "5000"))
# Bring-up default. "di" is the production target but its gate input is not wired
# or commissioned yet; "pause" needs no wiring and only already-working verbs.
GATE_MODE = os.getenv("WELDFLEX_GATE_MODE", "pause")
if GATE_MODE not in GATE_MODES:
    GATE_MODE = "pause"


robot =WeldFlexRobotService(robot_ip=ROBOT_IP)

# Hold the connection from process start, independent of any browser. Before this the
# page's 1s poll was the de-facto keepalive, so closing the last tab meant nothing ever
# retried a dropped link.
robot.start()


def _shutdown_robot(*_args) -> None:
    """Release the controller cleanly. Safe to call more than once."""
    try:
        job.shutdown()
    except Exception:
        pass
    try:
        robot.shutdown(timeout=5.0)
    except Exception:
        pass


atexit.register(_shutdown_robot)


def _install_signal_handlers() -> None:
    """Close the RPC session on SIGTERM/SIGINT.

    systemd sends SIGTERM on restart; without this the process dies with the session
    open and the controller is slow to release it, which shows up as a flaky reconnect
    on the next start. Only valid on the main thread, so guard for the reloader case.
    """
    def handler(signum, frame):
        _shutdown_robot()
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


_install_signal_handlers()

def _get_git_sha():
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=os.path.dirname(__file__),
            stderr=subprocess.DEVNULL,
        ).decode().strip()
    except Exception:
        return "dev"

GIT_SHA = _get_git_sha()

_tcp_calib: dict = {
    "points_recorded": set(),
    "drag_point": None,
    "drag_error": None,
    "record_error": None,
    "apply_error": None,
    "applied": False,
    "tcp_offset": None,
}
_tcp_lock = threading.Lock()

_RECIPES_PATH = os.path.join(os.path.dirname(__file__), 'recipes.json')
_rec_lock = threading.Lock()

# The part's welder voltage. Saved with the part and shown back; nothing in the
# weld sequence reads it yet. Optional, so None means "not set".
VOLTAGE_MAX_V = 200

def _parse_voltage(value):
    """(volts, error) from a form value. Blank is (None, None): not set."""
    text = (value or '').strip()
    if not text:
        return None, None
    try:
        volts = float(text)
    except ValueError:
        volts = None
    if volts is None or not volts.is_integer() or not 1 <= volts <= VOLTAGE_MAX_V:
        return None, f'Voltage must be a whole number from 1 to {VOLTAGE_MAX_V} V, got {text}.'
    return int(volts), None

def _parse_stud_reload_ms(value):
    try:
        reload_ms = int(float(value))
    except (TypeError, ValueError):
        return STUD_RELOAD_MS_DEFAULT
    return max(STUD_RELOAD_MS_MIN, min(STUD_RELOAD_MS_MAX, reload_ms))

def _recipes_load():
    try:
        with open(_RECIPES_PATH) as f:
            recipes = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    migrated = False
    has_single_shot = any(r.get('system') == SINGLE_SHOT_SYSTEM for r in recipes)
    for r in recipes:
        if not r.get('id'):
            r['id'] = str(uuid.uuid4())
            migrated = True
        # The Single Shot record used to be the Faceplate page's, found by name.
        if not has_single_shot and r.get('name') == LEGACY_FACEPLATE_RECIPE_NAME:
            r['system'] = SINGLE_SHOT_SYSTEM
            has_single_shot = True
            migrated = True
        # Live/Dry is picked per run now, never saved on the part, and the welder
        # profile became the DI check (Liberty ran with the DI checks bypassed).
        if 'arm_mode' in r:
            del r['arm_mode']
            migrated = True
        if 'welder_profile' in r:
            r.setdefault('di_check', r.pop('welder_profile') != 'liberty')
            migrated = True
        # The per-part DI check switch was removed 2026-10-02 (it existed to run
        # the Liberty welder): every part checks DI0/DI1 now. The field and the
        # run plumbing stay, and the Single Shot record keeps its own toggle.
        # The switch itself is archived at the archive/di-check-ui tag.
        if not r.get('system') and r.get('di_check') is not True:
            r['di_check'] = True
            migrated = True
        # Three heights since 2026-10-01. From 2026-09-22 until then retract_z
        # held the Search Height; before that safe_z did, and the travel height
        # was safe_z + high_z_clearance. Retract Z, the new between-stud plane,
        # starts at Safe Z (or the Search Height, if a part had that higher), so
        # a part travels as it did until someone lowers it.
        if not r.get('system') and 'search_z' not in r:
            try:
                if 'retract_z' in r:
                    search_z = float(r['retract_z'])
                    safe_z = float(r.get('safe_z', 60.0))
                else:
                    search_z = float(r.get('safe_z', 10.0))
                    safe_z = search_z + float(r.get('high_z_clearance', 50.0))
            except (TypeError, ValueError):
                search_z, safe_z = 10.0, 60.0
            r['search_z'] = search_z
            r['safe_z'] = safe_z
            r['retract_z'] = max(safe_z, search_z)
            r.pop('high_z_clearance', None)
            migrated = True
    if migrated:
        _recipes_save(recipes)
    return recipes

def _recipes_save(recipes):
    """Write via a temp file + os.replace so the library survives a mid-write crash.

    This used to truncate and rewrite in place, which was tolerable when it only ran
    on operator edits. It now also runs at the end of every production job, on a
    kiosk that gets powered off at the wall.
    """
    tmp_path = f"{_RECIPES_PATH}.tmp"
    with open(tmp_path, 'w') as f:
        json.dump(recipes, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, _RECIPES_PATH)

def _recipes_enrich(recipes):
    result = []
    for r in recipes:
        studs = r.get('studs', [])
        is_single_shot = r.get('system') == SINGLE_SHOT_SYSTEM
        safe_z = float(r.get('safe_z', 10.0 if is_single_shot else 60.0))
        ts = r.get('updated_at') or r.get('created_at', '')
        try:
            label = datetime.fromisoformat(ts).strftime('%b %d, %Y')
        except Exception:
            label = 'Never'
        result.append({
            **r,
            'studs_count': len(studs),
            'updated_label': label,
            'safe_z': safe_z,
            'retract_z': float(r.get('retract_z', safe_z)),
            'search_z': float(r.get('search_z', 10.0)),
            'part_z': float(r.get('part_z', 0.0)),
            'units': 'in' if r.get('units') == 'in' else 'mm',
            'stud_type': r.get('stud_type') or 'M4',
            'substrate': r.get('substrate') or 'Mild Steel',
            'pressure_setting': _parse_pressure(r.get('pressure_setting')),
            'di_check': bool(r.get('di_check', True)),
            'voltage': r.get('voltage'),
            'dsc_enabled': bool(r.get('dsc_enabled', False)),
            'stud_reload_ms': _parse_stud_reload_ms(r.get('stud_reload_ms')),
            # Parts saved before corners existed were all measured from zerozero.
            'origin_corner': part_origin.parse_corner(r.get('origin_corner')),
        })
    return result

# The one recipe record that backs the Admin page's Single Shot tool instead of a
# customer part: its target point, press settings and DI check. Kept in
# recipes.json (same schema, same _recipes_save/_recipes_load/`/ui/recipes/save`)
# rather than a parallel settings store, and marked `"system": "single_shot"` so
# it is found by that flag, never by its name. Every normal-facing parts list
# drops it (_hide_system_recipes) and /ui/job/load refuses it, so it only runs
# through /ui/single-shot/fire.
SINGLE_SHOT_SYSTEM = "single_shot"
# The name the record had as the Faceplate page's; _recipes_load tags it once.
LEGACY_FACEPLATE_RECIPE_NAME = "faceplates"
# part_id a shot runs under. It matches no recipe, so shots never fold into
# anyone's lifetime part stats.
SINGLE_SHOT_PART_ID = "__single_shot__"

def _single_shot_recipe():
    """Find (or create) the Single Shot settings record. Never returns None."""
    with _rec_lock:
        recipes = _recipes_load()
        existing = next((r for r in recipes if r.get('system') == SINGLE_SHOT_SYSTEM), None)
        if existing:
            return existing
        now = datetime.now(timezone.utc).isoformat()
        created = {
            'id': str(uuid.uuid4()),
            'name': 'Single Shot',
            'system': SINGLE_SHOT_SYSTEM,
            'studs': [],
            'safe_z': 10.0,
            'part_z': 0.0,
            'stud_type': 'M4',
            'substrate': 'Mild Steel',
            'pressure_setting': 20.0,
            'di_check': True,
            'created_at': now,
            'updated_at': now,
            'times_ran': 0,
            'avg_cycle_time': None,
            'last_run': None,
            'pause_points': [],
        }
        recipes.append(created)
        _recipes_save(recipes)
        return created

def _hide_system_recipes(recipes):
    """Drop tool-owned records (the Single Shot settings) from a parts listing.

    They live in the same recipes.json as customer parts, so anything that lists
    parts for the operator/manager to pick and run needs this filter — otherwise
    the Single Shot target would be runnable through the ordinary part pipeline
    (home moves and all).
    """
    return [r for r in recipes if not r.get('system')]

def _parse_studs(text):
    """Parse 'x,y\\nx,y' text → list of {x, y} dicts. Returns (list, error|None)."""
    studs = []
    for line in (text or '').splitlines():
        line = line.strip().rstrip(',')
        if not line:
            continue
        vals = line.split(',', 1)
        if len(vals) != 2:
            return [], f'Invalid line: {line!r}'
        try:
            studs.append({'x': float(vals[0]), 'y': float(vals[1])})
        except ValueError:
            return [], f'Non-numeric value: {line!r}'
    return studs, None

# The 30 in x 30 in bed, in mm: the X/Y range the part designer gives a stud
# (BED in static/js/part_designer.js). A Single Shot target is held to it too,
# so a shot can only be aimed where a part's stud could be.
BED_MM = 762.0

def _parse_target(x_raw, y_raw):
    """Parse the Single Shot target's X and Y fields → ([{x, y}], error|None).

    Both in mm from zerozero, the same frame a part's studs use.
    """
    point = {}
    for axis, raw in (('x', x_raw), ('y', y_raw)):
        label = f'Target {axis.upper()}'
        text = (raw or '').strip()
        if not text:
            return [], f'{label} is required.'
        try:
            value = float(text)
        except ValueError:
            return [], f'{label} must be a number, got {text!r}.'
        if not 0.0 <= value <= BED_MM:
            return [], f'{label} must be 0 to {BED_MM:g} mm, got {text}.'
        point[axis] = value
    return [point], None

_PREVIEW_PX = 200  # partials/studs_preview.html's plot square, inside a 20 px margin

def _preview_data(studs, origin_corner=part_origin.DEFAULT_CORNER):
    """Top-down plot of where a part's studs sit on the bed.

    Drawn the way the operator faces the bed and the part designer draws it:
    front at the bottom, zerozero's front-left corner bottom-left, +X right. The
    0,0 dot and the axis numbers follow the part's own corner. It plots the
    nominal bed and refuses nothing — the job load is where a stud is checked.
    """
    corner = part_origin.parse_corner(origin_corner)
    ref = part_origin.nominal_ref(corner)
    scale = _PREVIEW_PX / BED_MM
    points = []
    for i, s in enumerate(studs):
        bed_x, bed_y = part_origin.to_bed(s['x'], s['y'], corner, ref)
        points.append({'x_plot': round(bed_x * scale, 2),
                       'y_plot': round((BED_MM - bed_y) * scale, 2),
                       'index': i + 1})
    from_right = corner.endswith('_right')
    from_back = corner.startswith('back_')
    ticks = [0.0, BED_MM / 2, BED_MM]  # plot positions left→right / top→bottom
    return {
        'graph_points': points,
        'origin': {'cx': 20 + (_PREVIEW_PX if from_right else 0),
                   'cy': 20 + (0 if from_back else _PREVIEW_PX)},
        # Distance from the part's corner at each tick: along the bottom edge for
        # X, down the right edge for Y.
        'x_labels': [{'pos': 20 + t * scale,
                      'text': format_number(BED_MM - t if from_right else t)}
                     for t in ticks],
        'y_labels': [{'pos': 20 + t * scale,
                      'text': format_number(t if from_back else BED_MM - t)}
                     for t in ticks],
    }

def _stud_progress_from(record: dict) -> dict | None:
    """Where the next run of this part picks up, from a finished run's record.

    Only a live part run moves it: a dry run puts nothing on the plate. None
    when the run says nothing about studs (a single shot, a part run that
    never launched, or a record from before stud progress existed).
    """
    if record.get("kind", "part") != "part" or record.get("arm_mode") != "live":
        return None
    if record.get("next_stud") is None:
        return None
    if record.get("stud_progress_unavailable"):
        return None
    return {
        "next_stud": int(record["next_stud"]),
        "last_stud": record.get("last_stud"),
        "stud_count": record.get("stud_count"),
        "exact": bool(record.get("stud_progress_exact")),
        "ended_at": record.get("ended_at"),
        "run_id": record.get("run_id"),
    }


def _on_job_finish(record: dict) -> None:
    """Fold a finished run into the part's lifetime stats.

    `times_ran` / `avg_cycle_time` / `last_run` have existed in recipes.json since
    parts were introduced but were written once at creation and never updated.
    `stud_progress` is where the next live run picks up (_stud_progress_from);
    the Load modal prefills its Starting stud from it.
    """
    slack_notify.notify_liberty_finished(record)
    part_id = record.get("part_id")
    if not part_id:
        return
    cycles_done = int(record.get("cycles_done", 0) or 0)
    cycle_times = [float(t) for t in record.get("cycle_times") or []]
    with _rec_lock:
        recipes = _recipes_load()
        recipe = next((r for r in recipes if r.get("id") == part_id), None)
        if recipe is None:
            return
        prior_runs = int(recipe.get("times_ran", 0) or 0)
        prior_avg = recipe.get("avg_cycle_time")
        recipe["times_ran"] = prior_runs + cycles_done
        if cycle_times:
            # Running mean over every cycle this part has ever produced, not just
            # this job's.
            prior_total = float(prior_avg) * prior_runs if prior_avg else 0.0
            prior_n = prior_runs if prior_avg else 0
            count = prior_n + len(cycle_times)
            recipe["avg_cycle_time"] = round((prior_total + sum(cycle_times)) / count, 2)
        recipe["last_run"] = record.get("ended_at")
        progress = _stud_progress_from(record)
        if progress is not None:
            recipe["stud_progress"] = progress
        elif record.get("stud_progress_unavailable") and record.get("arm_mode") == "live":
            # A live run the controller couldn't track may have welded past
            # where the last tracked one stopped, so that number is stale.
            recipe.pop("stud_progress", None)
        _recipes_save(recipes)


job = JobManager(robot, on_finish=_on_job_finish, state_map=ROBOT_STATE_MAP,
                 weld_tuning=weld_tuning.load)

_ICONS = {
    "home":        '<path d="M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><polyline points="9 22 9 12 15 12 15 22"/>',
    "link_2":      '<path d="M15 7h3a5 5 0 0 1 5 5 5 5 0 0 1-5 5h-3m-6 0H6a5 5 0 0 1-5-5 5 5 0 0 1 5-5h3"/><line x1="8" y1="12" x2="16" y2="12"/>',
    "link_2_off":  '<path d="M9 17H7A5 5 0 0 1 7 7"/><path d="M15 7h2a5 5 0 0 1 4 8"/><line x1="8" y1="12" x2="12" y2="12"/><line x1="2" y1="2" x2="22" y2="22"/>',
    "play":        '<polygon points="5 3 19 12 5 21 5 3"/>',
    "pause":       '<rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/>',
    "square":      '<rect x="3" y="3" width="18" height="18" rx="2" ry="2"/>',
    "save":        '<path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><polyline points="17 21 17 13 7 13 7 21"/><polyline points="7 3 7 8 15 8"/>',
    "folder_open": '<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>',
    "trash_2":     '<polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><line x1="10" y1="11" x2="10" y2="17"/><line x1="14" y1="11" x2="14" y2="17"/>',
    "loader":      '<line x1="12" y1="2" x2="12" y2="6"/><line x1="12" y1="18" x2="12" y2="22"/><line x1="4.93" y1="4.93" x2="7.76" y2="7.76"/><line x1="16.24" y1="16.24" x2="19.07" y2="19.07"/><line x1="2" y1="12" x2="6" y2="12"/><line x1="18" y1="12" x2="22" y2="12"/><line x1="4.93" y1="19.07" x2="7.76" y2="16.24"/><line x1="16.24" y1="7.76" x2="19.07" y2="4.93"/>',
    "circle":      '<circle cx="12" cy="12" r="10"/>',
    "pen_tool":    '<path d="M15.707 21.293a1 1 0 0 1-1.414 0l-1.586-1.586a1 1 0 0 1 0-1.414l5.586-5.586a1 1 0 0 1 1.414 0l1.586 1.586a1 1 0 0 1 0 1.414z"/><path d="m18 13-1.375-6.874a1 1 0 0 0-.746-.776L3.235 2.028a1 1 0 0 0-1.207 1.207L5.35 15.879a1 1 0 0 0 .776.746L13 18"/><path d="m2.3 2.3 7.286 7.286"/><circle cx="11" cy="11" r="2"/>',
    "crosshair":   '<circle cx="12" cy="12" r="10"/><line x1="22" y1="12" x2="18" y2="12"/><line x1="6" y1="12" x2="2" y2="12"/><line x1="12" y1="6" x2="12" y2="2"/><line x1="12" y1="22" x2="12" y2="18"/>',
    "activity":    '<path d="M22 12h-2.48a2 2 0 0 0-1.93 1.46l-2.35 8.36a.25.25 0 0 1-.48 0L9.24 2.18a.25.25 0 0 0-.48 0l-2.35 8.36A2 2 0 0 1 4.48 12H2"/>',
    "settings":    '<path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"/><circle cx="12" cy="12" r="3"/>',
    "bot":              '<path d="M12 8V4H8"/><rect x="4" y="8" width="16" height="12" rx="2"/><path d="M2 14h2"/><path d="M20 14h2"/><path d="M15 13v2"/><path d="M9 13v2"/>',
    "layout_dashboard": '<rect x="3" y="3" width="7" height="9" rx="1"/><rect x="14" y="3" width="7" height="5" rx="1"/><rect x="14" y="12" width="7" height="9" rx="1"/><rect x="3" y="16" width="7" height="5" rx="1"/>',
    "menu":             '<line x1="4" y1="6" x2="20" y2="6"/><line x1="4" y1="12" x2="20" y2="12"/><line x1="4" y1="18" x2="20" y2="18"/>',
    "plus":             '<path d="M5 12h14"/><path d="M12 5v14"/>',
    "plus_circle":      '<circle cx="12" cy="12" r="10"/><path d="M8 12h8"/><path d="M12 8v8"/>',
    "image":            '<rect width="18" height="18" x="3" y="3" rx="2" ry="2"/><circle cx="9" cy="9" r="2"/><path d="m21 15-3.086-3.086a2 2 0 0 0-2.828 0L6 21"/>',
    "mouse_pointer_2":  '<path d="M4.037 4.688a.495.495 0 0 1 .651-.651l16 6.5a.5.5 0 0 1-.063.947l-6.124 1.58a2 2 0 0 0-1.438 1.435l-1.579 6.126a.5.5 0 0 1-.947.063z"/>',
    "x":                '<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>',
    "refresh_cw":       '<path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/><path d="M8 16H3v5"/>',
    "shield_alert":     '<path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z"/><path d="M12 8v4"/><path d="M12 16h.01"/>',
    # current_job.html has always asked for these three; icon_safe() degrades an
    # unregistered name to a plain circle without complaining, so they rendered as
    # dots rather than icons.
    "clipboard":        '<rect x="8" y="2" width="8" height="4" rx="1" ry="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/>',
    "repeat":           '<path d="m17 2 4 4-4 4"/><path d="M3 11v-1a4 4 0 0 1 4-4h14"/><path d="m7 22-4-4 4-4"/><path d="M21 13v1a4 4 0 0 1-4 4H3"/>',
    "lock":             '<rect width="18" height="11" x="3" y="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
    "wifi":             '<path d="M5 13a10 10 0 0 1 14 0"/><path d="M8.5 16.5a5 5 0 0 1 7 0"/><path d="M2 8.82a15 15 0 0 1 20 0"/><line x1="12" y1="20" x2="12.01" y2="20"/>',
    "radio":            '<path d="M4.9 19.1C1 15.2 1 8.8 4.9 4.9"/><path d="M7.8 16.2c-2.3-2.3-2.3-6.1 0-8.5"/><circle cx="12" cy="12" r="2"/><path d="M16.2 7.8c2.3 2.3 2.3 6.1 0 8.5"/><path d="M19.1 4.9C23 8.8 23 15.1 19.1 19"/>',
    "bar_chart_2":      '<line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/>',
    "zap":              '<path d="M4 14a1 1 0 0 1-.78-1.63l9.9-10.2a.5.5 0 0 1 .86.46l-1.92 6.02A1 1 0 0 0 13 10h7a1 1 0 0 1 .78 1.63l-9.9 10.2a.5.5 0 0 1-.86-.46l1.92-6.02A1 1 0 0 0 11 14z"/>',
    "arrow_down_to_line": '<path d="M12 17V3"/><path d="m6 11 6 6 6-6"/><path d="M19 21H5"/>',
    "globe":            '<circle cx="12" cy="12" r="10"/><path d="M12 2a14.5 14.5 0 0 0 0 20 14.5 14.5 0 0 0 0-20"/><path d="M2 12h20"/>',
    # Header State chip's FAULT / E-STOP display and the fault modal.
    "shield_check":     '<path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z"/><path d="m9 12 2 2 4-4"/>',
    "octagon_x":        '<path d="M2.586 16.726A2 2 0 0 1 2 15.312V8.688a2 2 0 0 1 .586-1.414l4.688-4.688A2 2 0 0 1 8.688 2h6.624a2 2 0 0 1 1.414.586l4.688 4.688A2 2 0 0 1 22 8.688v6.624a2 2 0 0 1-.586 1.414l-4.688 4.688a2 2 0 0 1-1.414.586H8.688a2 2 0 0 1-1.414-.586z"/><path d="m15 9-6 6"/><path d="m9 9 6 6"/>',
    "rotate_ccw":       '<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/>',
    "map_pin":          '<path d="M20 10c0 6-8 12-8 12s-8-6-8-12a8 8 0 0 1 16 0Z"/><circle cx="12" cy="10" r="3"/>',
    # static/img/stud-icon.svg. A filled shape, unlike the stroked set above, so the
    # group overrides the fill and stroke icon_safe() puts on the <svg>.
    "stud":             '<g fill="currentColor" stroke="none" transform="rotate(225 12 12)">'
                        '<path d="M4 4C4 3.17 4.67 2.5 5.5 2.5h4.8V0.4h3.4v2.1h4.8C19.33 2.5 20 3.17 20 4v1.5C20 6.33 19.33 7 18.5 7H16v1.3l-7.5 2.5v-2.1H8V7H5.5C4.67 7 4 6.33 4 5.5V4z"/>'
                        '<path d="M8.5 8.3l7.5-2.5v2.1l-7.5 2.5V8.3zm0 3.3l7.5-2.5v2.1l-7.5 2.5v-2.1zm0 3.3l7.5-2.5v2.1l-7.5 2.5v-2.1zm0 3.3l7.5-2.5v2.1l-7.5 2.5v-2.1zm0 3.3l7.5-2.5v2.8a1.2 1.2 0 0 1-1.2 1.2h-5.1a1.2 1.2 0 0 1-1.2-1.2v-0.3z"/>'
                        '</g>',
}

def icon_safe(name, fallback="circle", width=14, height=14, class_=""):
    paths = _ICONS.get(name) or _ICONS.get(fallback) or _ICONS["circle"]
    cls_attr = f' class="{class_}"' if class_ else ""
    return Markup(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
        f'stroke-linecap="round" stroke-linejoin="round"{cls_attr}>'
        f'{paths}</svg>'
    )

app.jinja_env.globals["icon_safe"] = icon_safe
# A call rather than a value, so the part designer reads the calibration at render
# time, through the same check the DSC build makes (lua_builder.dynamic_stud_legs).
app.jinja_env.globals["dsc_calibrated"] = lambda: default_dsc_calibration() is not None
# Run History shows each run's press gain the way the Admin page writes it.
app.jinja_env.globals["format_gain"] = weld_tuning.format_gain

@app.route("/")
def landing():
    return render_template("landing.html")

@app.route("/operator")
def operator():
    return render_template("operator.html", page_title="Operator")

@app.route("/manager")
def manager_root():
    return redirect("/manager/part-designer")

@app.route("/manager/part-designer")
def manager_part_designer_page():
    return render_template("manager.html", page_title="Part Designer", active_tab="part-designer")

@app.route("/manager/settings")
def manager_settings_page():
    return render_template("manager.html", page_title="Settings", active_tab="settings")

@app.route("/manager/reports")
def manager_reports_page():
    # The page includes the reports partial itself, so it needs the same part
    # list /ui/manager/reports gives it, or the Part filter offers no parts.
    recipes = _recipes_enrich(_recipes_load())
    return render_template("manager.html", page_title="Reports", active_tab="reports",
                           recipes=recipes)

@app.route("/operator/admin")
def admin():
    settings = {
        # The live target, not the last-saved .env value — these can differ.
        "robot_ip": robot.robot_ip,
        "controller_host": os.getenv("WELDFLEX_CONTROLLER_HOST", robot.robot_ip),
        "program_path": os.getenv("WELDFLEX_PROGRAM_PATH", "/fruser/"),
        "studs_data_path": os.getenv("WELDFLEX_STUDS_DATA_PATH", "/fruser/studs/"),
        "status_interval_ms": os.getenv("WELDFLEX_STATUS_INTERVAL_MS", "1000"),
    }
    return render_template("admin.html", page_title="Admin", settings=settings,
                           tuning=weld_tuning.load(), tuning_limits=weld_tuning)

@app.route("/operator/robot-web")
def robot_web_page():
    # The controller sends X-Frame-Options: SAMEORIGIN, so the iframe only works
    # through the kiosk's loopback proxy (deploy/rpi/nginx-robot-web.conf).
    # Elsewhere the frame is refused and the page offers a plain link instead.
    # Same hostname the page was loaded from (the kiosk uses `localhost`): to the
    # browser, localhost and 127.0.0.1 are different sites, so a frame on the
    # other one gets its login cookie blocked as third-party and loops on login.
    page_host = request.host.rsplit(":", 1)[0] if not request.host.endswith("]") else request.host
    default_url = f"http://{page_host}:8081/" if KIOSK_MODE else f"http://{robot.robot_ip}/"
    return render_template(
        "robot_web.html", page_title="Robot Web App",
        content_class="app-content-scroll-locked",
        # The header costs ~95 of the panel's 500 CSS px; the page floats its
        # own small Home button instead.
        hide_header=True,
        robot_web_url=os.getenv("WELDFLEX_ROBOT_WEB_URL", default_url),
        direct_url=f"http://{robot.robot_ip}/",
    )

@app.route("/ui/weld-tuning/save", methods=["POST"])
def ui_weld_tuning_save():
    """Save weld.lua's search speed and press gain. They apply from the next Run,
    so a job already running keeps the settings it started with."""
    try:
        tuning = weld_tuning.WeldTuning(
            search_speed_mms=request.form.get("search_speed_mms", ""),
            press_gain=request.form.get("press_gain", ""),
        )
        weld_tuning.save(tuning)
    except (ValueError, OSError) as e:
        return render_template("partials/command_result.html", ok=False, title="Weld Tuning",
                               payload={"error": str(e)})
    return render_template(
        "partials/command_result.html", ok=True, title="Weld Tuning",
        payload={"summary": f"Search {tuning.search_speed_mms:g} mm/s, press gain "
                            f"{weld_tuning.format_gain(tuning.press_gain)} from the next Run."},
    )

@app.route("/ui/settings/save", methods=["POST"])
def ui_settings_save():
    fields = ["robot_ip", "controller_host", "program_path", "studs_data_path", "status_interval_ms"]
    env_keys = {
        "robot_ip": "WELDFLEX_ROBOT_IP",
        "controller_host": "WELDFLEX_CONTROLLER_HOST",
        "program_path": "WELDFLEX_PROGRAM_PATH",
        "studs_data_path": "WELDFLEX_STUDS_DATA_PATH",
        "status_interval_ms": "WELDFLEX_STATUS_INTERVAL_MS",
    }
    env_path = os.path.join(os.path.dirname(__file__), '..', '.env')
    try:
        try:
            with open(env_path) as f:
                lines = f.readlines()
        except FileNotFoundError:
            lines = []
        existing = {}
        for line in lines:
            if "=" in line and not line.strip().startswith("#"):
                k, _, v = line.partition("=")
                existing[k.strip()] = v.rstrip("\n")
        for field in fields:
            val = request.form.get(field, "").strip()
            if val:
                existing[env_keys[field]] = val
        with open(env_path, "w") as f:
            for k, v in existing.items():
                f.write(f"{k}={v}\n")

        payload = {}
        # Retarget the live connection too. Writing .env alone used to leave the running
        # process talking to the old address until someone restarted it.
        new_ip = request.form.get("robot_ip", "").strip()
        if new_ip:
            if robot.set_robot_ip(new_ip):
                payload["reconnecting_to"] = new_ip
            os.environ["WELDFLEX_ROBOT_IP"] = robot.robot_ip
        for field in fields:
            val = request.form.get(field, "").strip()
            if val:
                os.environ[env_keys[field]] = val
        ok = True
    except Exception as e:
        ok, payload = False, {"error": str(e)}
    return render_template("partials/command_result.html", ok=ok, title="Save Settings", payload=payload)

# What the operator's part details modal shows. Sent with the page, so tapping a
# part name opens it with no round trip.
_PART_DETAIL_KEYS = (
    'id', 'name', 'studs_count', 'safe_z', 'retract_z', 'search_z', 'part_z',
    'units', 'stud_type', 'substrate', 'pressure_setting', 'voltage', 'speed',
    'dsc_enabled', 'stud_reload_ms', 'origin_corner', 'stud_progress',
)

def _part_details(recipes):
    details = []
    for r in recipes:
        studs = r.get('studs')
        details.append({
            **{key: r.get(key) for key in _PART_DETAIL_KEYS},
            'studs': studs if isinstance(studs, list) else [],
        })
    return details

@app.route("/operator/parts")
def parts():
    recipe_name = request.args.get('recipe_name', None)
    with _rec_lock:
        all_recipes = _recipes_load()
    enriched = _recipes_enrich(_hide_system_recipes(all_recipes))
    studs_text = ''
    recipe = None
    if recipe_name is not None:
        match = next((r for r in enriched if r['name'] == recipe_name), None)
        if match:
            recipe = match
            raw = match.get('studs', '')
            if isinstance(raw, list):
                studs_text = '\n'.join(f"{s['x']},{s['y']}" for s in raw)
            else:
                studs_text = raw
    return render_template('parts.html',
                           page_title='Parts',
                           recipes=enriched,
                           part_details=_part_details(enriched),
                           recipe=recipe,
                           recipe_name=recipe_name,
                           studs_text=studs_text)

@app.route('/ui/recipes/save', methods=['POST'])
def ui_recipes_save():
    name      = (request.form.get('recipe_name') or '').strip()
    recipe_id = (request.form.get('recipe_id')   or '').strip()
    if not name:
        return render_template('partials/command_result.html', ok=False,
                               title='Save Recipe', payload={'error': 'Recipe name is required'})

    try:
        safe_z = float(request.form.get('safe_z') or 60.0)
    except ValueError:
        safe_z = 60.0

    def height(field):
        """None when the form doesn't carry the field, so the saved value stays."""
        try:
            return float(request.form[field])
        except (KeyError, ValueError):
            return None

    retract_z = height('retract_z')
    search_z = height('search_z')
    # A page loaded before Retract Z existed (2026-10-01) still posts the
    # Search Height as retract_z, and no search_z. Read it as what it meant.
    if 'search_z' not in request.form and 'retract_z' in request.form:
        search_z, retract_z = retract_z, None

    try:
        part_z = float(request.form.get('part_z') or 0.0)
    except ValueError:
        part_z = 0.0

    stud_type = (request.form.get('stud_type') or 'M4').strip()
    substrate = (request.form.get('substrate') or 'Mild Steel').strip()
    try:
        pressure_setting = float(request.form.get('pressure_setting') or 20.0)
    except (ValueError, TypeError):
        pressure_setting = _parse_pressure(request.form.get('pressure_setting'))
    units = 'in' if request.form.get('units') == 'in' else 'mm'

    speed_raw = (request.form.get('speed') or '').strip()
    try:
        speed = max(1, min(100, int(float(speed_raw)))) if speed_raw else None
    except ValueError:
        speed = None
    dsc_enabled = request.form.get('dsc_enabled') == '1'
    stud_reload_ms = _parse_stud_reload_ms(request.form.get('stud_reload_ms'))
    di_check_raw = request.form.get('di_check')
    # Only the Single Shot record still has a DI check to set; a part's is
    # always on (see _recipes_load). A form without the field keeps the saved value.
    di_check = None if di_check_raw is None else di_check_raw.strip() != '0'
    # Same keep-if-missing rule: only the part designer sends a voltage.
    voltage, voltage_error = (None, None)
    if 'voltage' in request.form:
        voltage, voltage_error = _parse_voltage(request.form.get('voltage'))
        if voltage_error:
            return render_template('partials/command_result.html', ok=False,
                                   title='Save Recipe', payload={'error': voltage_error})
    # Same for the origin corner: only the part designer sends it, and the
    # operator Parts editor's save must not reset a part to front-left.
    origin_corner_raw = request.form.get('origin_corner')
    try:
        origin_corner = (None if origin_corner_raw is None
                         else part_origin.parse_corner(origin_corner_raw, strict=True))
    except ValueError as exc:
        return render_template('partials/command_result.html', ok=False,
                               title='Save Recipe', payload={'error': str(exc)})

    studs_json = (request.form.get('studs_json') or '').strip()
    studs_text = (request.form.get('studs_text') or '').strip()
    studs_error = None
    if 'target_x' in request.form or 'target_y' in request.form:
        # The Single Shot settings form: its one point, as separate X and Y.
        studs, studs_error = _parse_target(request.form.get('target_x'),
                                           request.form.get('target_y'))
    elif studs_json:
        try:
            studs = json.loads(studs_json)
        except (json.JSONDecodeError, ValueError):
            studs = []
    elif studs_text:
        studs, studs_error = _parse_studs(studs_text)
    else:
        studs = []
    if studs_error:
        # Refuse the save: storing an empty list here erased the saved studs.
        return render_template('partials/command_result.html', ok=False,
                               title='Save Recipe', payload={'error': studs_error})
    with _rec_lock:
        recipes = _recipes_load()
        if recipe_id:
            existing = next((r for r in recipes if r.get('id') == recipe_id), None)
        else:
            # Never by name onto a tool-owned record: a part that shares the
            # Single Shot record's name must not overwrite its settings.
            existing = next((r for r in recipes if r['name'] == name and not r.get('system')), None)
        saved = existing or {}
        if search_z is None:
            search_z = float(saved.get('search_z', 10.0))
        if retract_z is None:
            retract_z = float(saved.get('retract_z', safe_z))
        if not saved.get('system'):
            try:
                check_travel_heights(retract_z, search_z, safe_z)
            except ValueError as exc:
                return render_template('partials/command_result.html', ok=False,
                                       title='Save Recipe', payload={'error': str(exc)})
        now = datetime.now(timezone.utc).isoformat()
        if existing:
            if existing.get('studs') != studs:
                # Stud numbers no longer mean the same studs, so where the last
                # live run stopped says nothing about this part any more.
                existing.pop('stud_progress', None)
            existing['name']             = name
            existing['studs']            = studs
            existing['safe_z']           = safe_z
            existing['retract_z']        = retract_z
            existing['search_z']         = search_z
            existing['part_z']           = part_z
            existing.pop('high_z_clearance', None)
            existing['units']            = units
            existing['stud_type']        = stud_type
            existing['substrate']       = substrate
            existing['pressure_setting'] = pressure_setting
            if existing.get('system'):
                if di_check is not None:
                    existing['di_check'] = di_check
            else:
                existing['di_check']     = True
            if 'voltage' in request.form:
                existing['voltage']      = voltage
            if origin_corner is not None:
                existing['origin_corner'] = origin_corner
            existing['speed']            = speed
            existing['dsc_enabled']      = dsc_enabled
            existing['stud_reload_ms']   = stud_reload_ms
            existing['updated_at']       = now
            saved_id = existing['id']
        else:
            saved_id = str(uuid.uuid4())
            recipes.append({
                'id': saved_id,
                'name': name,
                'studs': studs,
                'safe_z': safe_z,
                'retract_z': retract_z,
                'search_z': search_z,
                'part_z': part_z,
                'units': units,
                'stud_type': stud_type,
                'substrate': substrate,
                'pressure_setting': pressure_setting,
                'di_check': True,
                'voltage': voltage,
                'origin_corner': origin_corner or part_origin.DEFAULT_CORNER,
                'speed': speed,
                'dsc_enabled': dsc_enabled,
                'stud_reload_ms': stud_reload_ms,
                'created_at': now,
                'updated_at': now,
                'times_ran': 0,
                'avg_cycle_time': None,
                'last_run': None,
                'pause_points': [],
            })
        _recipes_save(recipes)
    resp = make_response(render_template('partials/command_result.html', ok=True,
                                         title='Save Recipe', payload={'name': name}))
    resp.headers['X-Recipe-Id'] = saved_id
    return resp

@app.route('/ui/parts/delete', methods=['POST'])
def ui_parts_delete():
    recipe_id = (request.form.get('recipe_id')   or '').strip()
    name      = (request.form.get('recipe_name') or '').strip()
    if not recipe_id and not name:
        return render_template('partials/command_result.html', ok=False,
                               title='Delete Recipe', payload={'error': 'No recipe identifier'})
    with _rec_lock:
        recipes = _recipes_load()
        before = len(recipes)
        # Tool-owned records (the Single Shot settings) are never deleted here.
        if recipe_id:
            recipes = [r for r in recipes if r.get('id') != recipe_id or r.get('system')]
        else:
            recipes = [r for r in recipes if r['name'] != name or r.get('system')]
        _recipes_save(recipes)
    deleted = len(recipes) < before
    resp = make_response(render_template(
        'partials/command_result.html', ok=deleted, title='Delete Recipe',
        payload={} if deleted else {'error': 'Recipe not found'}))
    if deleted:
        resp.headers['HX-Redirect'] = '/operator/parts'
    return resp

@app.route('/ui/studs-preview')
def ui_studs_preview():
    text = request.args.get('studs_text', '')
    studs, err = _parse_studs(text)
    if err:
        return render_template('partials/studs_preview.html', ok=False, preview={'error': err})
    return render_template('partials/studs_preview.html', ok=True,
                           preview=_preview_data(studs, request.args.get('origin_corner')))

@app.route('/ui/manager/parts-list')
def ui_manager_parts_list():
    with _rec_lock:
        recipes = _recipes_load()
    return jsonify(_recipes_enrich(_hide_system_recipes(recipes)))

@app.route('/ui/manager/part-points')
def ui_manager_part_points():
    recipe_id = request.args.get('id',   '').strip()
    name      = request.args.get('name', '').strip()
    with _rec_lock:
        recipes = _recipes_load()
    enriched = _recipes_enrich(recipes)
    if recipe_id:
        recipe = next((r for r in enriched if r.get('id') == recipe_id), None)
    else:
        recipe = next((r for r in enriched if r['name'] == name), None)
    if not recipe:
        return jsonify({'ok': False, 'error': 'Not found'}), 404
    return jsonify({
        'ok': True,
        'points': recipe.get('studs', []),
        'recipe': recipe
    })

@app.context_processor
def inject_defaults():
    return {
        "kiosk_mode": KIOSK_MODE,
        "git_sha": GIT_SHA,
        # Server-rendered first paint, before htmx takes over the polling. Reads the
        # same snapshot the /ui/connection partial does, so the chips don't flash a
        # placeholder state on every page load.
        "init_connection_snapshot": _connection_snapshot(),
    }

# ---------------------------------------------------------------------------
# Job run manager — /ui/job/<action>
#
# These routes are thin adapters over `job` (backend/job_manager.py). All job
# state, cycle counting and history live there; nothing about a run is kept in
# this module. A command that is illegal from the current state raises JobError
# and is shown inline in the panel rather than as a toast.
# ---------------------------------------------------------------------------

def _job_panel(snap=None, note=None):
    """Render the current-job panel from an immutable snapshot."""
    return render_template(
        "partials/current_job.html",
        job=(job.snapshot() if snap is None else snap),
        conn=_connection_snapshot(),
        note=note,
    )


def _job_command(fn):
    """Run a manager command and re-render the panel, illegal transitions included."""
    try:
        return _job_panel(fn())
    except JobError as exc:
        return _job_panel(note=str(exc))


@app.route("/ui/job/load", methods=["POST"])
def ui_job_load():
    """Queue a part from the parts page. JSON in/out — the caller redirects.

    Live or Dry is the operator's choice for this run and has no default: a
    request without one is refused, never guessed. The DI check comes from the
    part itself.

    `start_stud` resumes a part that faulted partway. 1, the modal's default,
    is the whole part; anything that isn't one of the part's studs is refused
    by JobManager.load(), not rounded to one.
    """
    part_id = (request.form.get("recipe_id") or request.form.get("part_id") or "").strip()
    try:
        cycles = max(1, int(request.form.get("cycles", "1")))
    except ValueError:
        cycles = 1
    arm_mode = (request.form.get("arm_mode") or "").strip().lower()
    if arm_mode not in ARM_MODES:
        return jsonify({"ok": False, "error": "Choose Live or Dry for this run."}), 400
    gate_mode = (request.form.get("gate_mode") or GATE_MODE).strip()
    with _rec_lock:
        recipes = _recipes_load()
    enriched = _recipes_enrich(_hide_system_recipes(recipes))
    recipe = next((r for r in enriched if r.get("id") == part_id), None)
    if not recipe:
        return jsonify({"ok": False, "error": "Part not found"}), 404
    speed_raw = (request.form.get("speed") or "").strip()
    try:
        speed = max(1, min(100, int(float(speed_raw)))) if speed_raw else recipe.get("speed")
    except ValueError:
        speed = recipe.get("speed")
    try:
        job.load(
            part_id,
            recipe["name"],
            recipe.get("studs", []),
            cycles,
            arm_mode=arm_mode,
            di_check=recipe["di_check"],
            gate_mode=gate_mode,
            safe_z=recipe["safe_z"],
            retract_z=recipe["retract_z"],
            search_z=recipe["search_z"],
            part_z=recipe.get("part_z", 0.0),
            pressure_setting=recipe.get("pressure_setting", "high"),
            stud_type=recipe.get("stud_type", "M4"),
            substrate=recipe.get("substrate", "Mild Steel"),
            speed=speed,
            dsc_enabled=recipe.get("dsc_enabled", False),
            stud_reload_ms=recipe.get("stud_reload_ms"),
            origin_corner=recipe["origin_corner"],
            start_stud=request.form.get("start_stud"),
        )
    except JobError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    return jsonify({"ok": True})


@app.route("/ui/job/start", methods=["POST"])
def ui_job_start():
    return _job_command(job.start)


@app.route("/ui/job/pause", methods=["POST"])
def ui_job_pause():
    return _job_command(job.pause)


@app.route("/ui/job/resume", methods=["POST"])
def ui_job_resume():
    return _job_command(job.resume)


@app.route("/ui/job/continue", methods=["POST"])
def ui_job_continue():
    return _job_command(job.continue_)


@app.route("/ui/job/stop", methods=["POST"])
def ui_job_stop():
    return _job_command(job.stop)


@app.route("/ui/job/clear", methods=["POST"])
def ui_job_clear():
    return _job_command(job.clear)


@app.route("/ui/job/status")
def ui_job_status():
    """Read-only. The monitor thread advances the job; this only reports it."""
    return _job_panel()


@app.route("/ui/job/history")
def ui_job_history():
    attempted, completed = job.today_stats()
    return render_template(
        "partials/job_history.html",
        runs=job.history(limit=20),
        today_attempted=attempted,
        today_completed=completed,
    )


@app.route("/operator/job-history")
def job_history_page():
    return render_template("job_history.html", page_title="Run History")


@app.route("/operator/single-shot")
def single_shot_page():
    recipe = _recipes_enrich([_single_shot_recipe()])[0]
    studs = recipe.get('studs') or []
    target = studs[0] if studs else None
    return render_template(
        "single_shot.html", page_title="Single Shot",
        recipe=recipe, target=target, bed_mm=BED_MM,
    )

@app.route("/ui/single-shot/move-position", methods=["POST"])
def ui_single_shot_move_position():
    """Move the weld head to the Single Shot target (X, Y) at safe height."""
    if job.snapshot().active:
        return render_template(
            "partials/command_result.html", ok=False, title="Move to Position",
            payload={"error": "A job is running — stop the active job first."},
        )
    recipe = _single_shot_recipe()
    studs = recipe.get('studs') or []
    if not studs:
        return render_template(
            "partials/command_result.html", ok=False, title="Move to Position",
            payload={"error": "No target set. Save target X/Y in Settings first."},
        )
    target = studs[0]
    safe_z = float(recipe.get('safe_z', 10.0))
    part_z = float(recipe.get('part_z', 0.0))
    approach_z = part_z + safe_z
    x_val = float(target.get('x', 0.0))
    y_val = float(target.get('y', 0.0))

    program = (
        "tool = 2\n"
        "blend = -1\n"
        "wobj = 2\n"
        "speed = 25\n"
        f"targetX = {x_val}\n"
        f"targetY = {y_val}\n"
        f"APPROACH_Z = {approach_z}\n"
        "PointsOffsetEnable(0, targetX, targetY, APPROACH_Z, 0, 0, 0)\n"
        "PTP(zerozero, speed, -1, 0)\n"
        "PointsOffsetDisable()\n"
    )

    try:
        with tempfile.NamedTemporaryFile("w", suffix=".lua", delete=False, encoding="utf-8") as tf:
            tf.write(program)
            tmp_path = tf.name
        try:
            robot.upload_and_run(tmp_path)
            ok, payload = True, {"target": f"X={x_val:.1f}, Y={y_val:.1f}, Z={approach_z:.1f}"}
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
    except Exception as e:
        ok, payload = False, {"error": str(e)}

    return render_template("partials/command_result.html", ok=ok, title="Move to Position", payload=payload)


@app.route("/ui/single-shot/fire", methods=["POST"])
def ui_single_shot_fire():
    """Weld once at the saved target through JobManager (programs/single_shot.lua).

    Live or Dry comes from the page's confirm modal for this shot and has no
    default; the DI check comes from the Single Shot settings.
    """
    title = "Single Shot"
    arm_mode = (request.form.get('arm_mode') or '').strip().lower()
    if arm_mode not in ARM_MODES:
        return render_template(
            "partials/command_result.html", ok=False, title=title,
            payload={"error": "Choose Live or Dry for this shot."},
        )
    recipe = _recipes_enrich([_single_shot_recipe()])[0]
    studs = recipe.get('studs') or []
    if not studs:
        return render_template(
            "partials/command_result.html", ok=False, title=title,
            payload={"error": "No target set — save X/Y in Settings first."},
        )
    try:
        job.load(
            SINGLE_SHOT_PART_ID, "Single Shot", studs[:1], 1,
            arm_mode=arm_mode,
            di_check=recipe['di_check'],
            kind="single_shot",
            gate_mode="none",
            safe_z=recipe['safe_z'],
            part_z=recipe['part_z'],
            pressure_setting=recipe['pressure_setting'],
            stud_type=recipe['stud_type'],
            substrate=recipe['substrate'],
            speed=recipe.get('speed'),
        )
        job.start()
        ok, payload = True, {
            "message": f"{arm_mode.capitalize()} shot launched",
            "di_check": "on" if recipe['di_check'] else "off",
        }
    except JobError as exc:
        ok, payload = False, {"error": str(exc)}
    except Exception as e:
        ok, payload = False, {"error": str(e)}

    return render_template("partials/command_result.html", ok=ok, title=title, payload=payload)


@app.route("/ui/single-shot/move-home", methods=["POST"])
def ui_single_shot_move_home():
    """Move robot to home position (PTP homewf)."""
    if job.snapshot().active:
        return render_template(
            "partials/command_result.html", ok=False, title="Move Home",
            payload={"error": "A job is running — stop the active job first."},
        )
    recipe = _single_shot_recipe()
    safe_z = float(recipe.get('safe_z', 10.0))
    part_z = float(recipe.get('part_z', 0.0))
    approach_z = part_z + safe_z

    program = (
        "tool = 2\n"
        "blend = -1\n"
        "wobj = 2\n"
        "speed = 25\n"
        f"APPROACH_Z = {approach_z}\n"
        "PointsOffsetEnable(0, 0, 0, APPROACH_Z, 0, 0, 0)\n"
        "PTP(zerozero, speed, -1, 0)\n"
        "PointsOffsetDisable()\n"
        "PTP(homewf, speed, -1, 0)\n"
    )

    try:
        with tempfile.NamedTemporaryFile("w", suffix=".lua", delete=False, encoding="utf-8") as tf:
            tf.write(program)
            tmp_path = tf.name
        try:
            robot.upload_and_run(tmp_path)
            ok, payload = True, {"target": "homewf"}
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
    except Exception as e:
        ok, payload = False, {"error": str(e)}

    return render_template("partials/command_result.html", ok=ok, title="Move Home", payload=payload)


@app.route("/ui/parts/goto", methods=["POST"])
def ui_parts_goto():
    """Move the robot to a single stud's X/Y at the part's Safe Z.

    Safe Z, not the Search Height: it is the height that clears fixtures on
    the bed, and the one every run traverse uses (owner, 2026-09-22).

    Takes x/y/safe_z/part_z/origin_corner straight from the request (the
    designer's in-memory state, which may be unsaved) rather than the persisted
    recipe. X/Y are measured from the part's corner and resolved to zerozero
    offsets the same way a run's studs are, from that corner's taught point.

    The move is point_moves' straight up, level, straight down, never a PTP:
    a joint-space sweep here swung the head into the arm (2026-09-25).
    """
    try:
        x = float(request.form.get("x"))
        y = float(request.form.get("y"))
    except (TypeError, ValueError):
        return render_template(
            "partials/command_result.html", ok=False, title="Goto",
            payload={"error": "Missing or invalid stud X/Y."},
        )
    safe_z = float(request.form.get("safe_z") or 60.0)
    part_z = float(request.form.get("part_z") or 0.0)
    high_z = part_z + safe_z

    try:
        current, zerozero = _live_move_poses()
        corner = part_origin.parse_corner(request.form.get("origin_corner"), strict=True)
        ref = part_origin.read_corner_ref(
            corner, lambda name: zerozero if name == "zerozero" else robot.teach_point_pose(name))
        bed_x, bed_y = part_origin.resolve_point(x, y, corner, ref, what="Stud")
        plan = point_moves.plan_offset_move(f"stud at x={x:g}, y={y:g}", current, zerozero,
                                            (bed_x, bed_y, high_z))
        _check_base_keepout(plan, "This stud")
    except ValueError as exc:  # PointMoveError, or a corner point missing/mis-taught
        return render_template(
            "partials/command_result.html", ok=False, title="Goto",
            payload={"error": str(exc)},
        )
    if not (plan.do_lift or plan.do_travel or plan.do_descend):
        return render_template("partials/command_result.html", ok=True, title="Goto",
                               payload={"message": "Already above this stud"})

    try:
        with tempfile.NamedTemporaryFile("w", suffix=".lua", delete=False, encoding="utf-8") as tf:
            tf.write(point_moves.build_program(plan))
            tmp_path = tf.name
        try:
            robot.upload_and_run(tmp_path)
            ok, payload = True, {"target": f"x={x}, y={y}, z={high_z:g}"}
            log.info("goto stud x=%g y=%g corner=%s ref=(%.1f, %.1f) -> offset (%.1f, %.1f)",
                     x, y, corner, ref.x_mm, ref.y_mm, bed_x, bed_y)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
    except Exception as e:
        ok, payload = False, {"error": str(e)}

    return render_template("partials/command_result.html", ok=ok, title="Goto", payload=payload)


@app.route("/ui/single-shot/feed", methods=["POST"])
def ui_single_shot_feed():
    """Manually advance the stud feeder — DO1 high for FEED_PULSE_S, then low.

    Refused while a job is active, because DO1 belongs to the running program.
    A host write during a job would race the running program.
    """
    if job.snapshot().active:
        return render_template(
            "partials/command_result.html", ok=False, title="Feed",
            payload={"error": "A job is running — the program owns the feeder output."},
        )
    try:
        robot.pulse_do(FEED_DO, FEED_PULSE_S)
        ok, payload = True, {}
    except Exception as e:
        ok, payload = False, {"error": str(e)}
    return render_template("partials/command_result.html", ok=ok, title="Feed", payload=payload)


@app.route("/operator/calibration")
def calibration():
    return render_template("calibration.html", page_title="Calibration")

_JOG_SETTINGS_PATH = os.path.join(os.path.dirname(__file__), 'jog_settings.json')
_JOG_DEFAULTS = {"step": 30.0, "vel": 10.0}

def _jog_settings_load():
    """Last-used jog step/velocity, so the operator isn't re-typing them every visit."""
    settings = dict(_JOG_DEFAULTS)
    try:
        with open(_JOG_SETTINGS_PATH) as f:
            saved = json.load(f)
        for key in settings:
            if key in saved:
                settings[key] = float(saved[key])
    except (OSError, ValueError, TypeError):
        pass
    return settings

def _jog_settings_save(settings):
    tmp_path = f"{_JOG_SETTINGS_PATH}.tmp"
    with open(tmp_path, 'w') as f:
        json.dump(settings, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, _JOG_SETTINGS_PATH)

@app.route("/operator/jog")
def jog_page():
    return render_template("jog.html", page_title="Jog", jog_settings=_jog_settings_load(),
                           status_interval_ms=int(os.getenv("WELDFLEX_STATUS_INTERVAL_MS", "1000")))

@app.route("/ui/jog/settings", methods=["POST"])
def ui_jog_settings():
    """Save the step/velocity fields as the new defaults. Bad input is ignored, not saved."""
    settings = _jog_settings_load()
    for key, field, lo, hi in (("step", "cartesian_step", 0, 1000), ("vel", "jog_velocity", 0, 100)):
        try:
            value = float(request.form.get(field, ""))
        except ValueError:
            continue
        if lo < value <= hi:
            settings[key] = value
    try:
        _jog_settings_save(settings)
    except OSError as e:
        return (str(e), 500)
    return ("", 204)

@app.route("/ui/jog/status")
def ui_jog_status():
    try:
        pose = robot.jog_pose()
        labels = [f"{v:.2f}" for v in pose]
    except Exception:
        labels = ["—"] * 6
    return render_template("partials/jog_status.html", snapshot={"tcp_pose_labels": labels})

@app.route("/ui/jog/move", methods=["POST"])
def ui_jog_move():
    try:
        robot.jog_step(
            mode=request.form.get("mode", "cartesian"),
            frame=request.form.get("cartesian_frame", "base"),
            axis=request.form.get("axis", ""),
            direction=request.form.get("direction", ""),
            step=float(request.form.get("cartesian_step") or _JOG_DEFAULTS["step"]),
            vel=float(request.form.get("jog_velocity") or _JOG_DEFAULTS["vel"]),
        )
        return ("", 204)
    except Exception as e:
        return (str(e), 500)

@app.route("/ui/jog/stop", methods=["POST"])
def ui_jog_stop():
    try:
        robot.jog_stop()
    except Exception:
        pass
    return ("", 204)

@app.route("/operator/calibration/force-sensor")
def force_sensor():
    return render_template("force_sensor.html", page_title="Force Sensor")

# Named points taught on the controller that the Points page can send the TCP to.
# `name` is the controller's point name, as the Lua programs reference it.
# `taught=False` shows the card but disables it, until the point exists on the
# controller.
POINTS = [
    {"name": "zerozero", "label": "Zero Zero", "icon": "crosshair", "taught": True,
     "desc": "Front-left bed corner, the part origin"},
    {"name": "homewf",   "label": "Home",      "icon": "home",      "taught": True,
     "desc": "WeldFlex home, where every run starts and ends"},
    {"name": "pitstop",  "label": "Pit Stop",  "icon": "map_pin",   "taught": True,
     "desc": "Service position"},
]
# The Liberty Test's two points. Not on the Points page grid; the Liberty Test
# page moves to liberty_air through the same plan/move routes.
LIBERTY_POINTS = [
    {"name": liberty_test.AIR_POINT, "label": "Liberty Air", "icon": "map_pin", "taught": True,
     "desc": "Above the Liberty test spot; each cycle starts and ends here"},
    {"name": liberty_test.GROUND_POINT, "label": "Liberty Ground", "icon": "map_pin", "taught": True,
     "desc": "Where the Liberty gun fires"},
]
_POINTS_BY_NAME = {p["name"]: p for p in POINTS + LIBERTY_POINTS}

@app.route("/operator/points")
def points_page():
    return render_template("points.html", page_title="Points", points=POINTS,
                           status_interval_ms=int(os.getenv("WELDFLEX_STATUS_INTERVAL_MS", "1000")))

def _plan_point_move(point_name, mode):
    """Plan a Points-page move from the robot's live state. Raises PointMoveError.

    Reads the pose and frames fresh every time, so the plan the modal showed
    and the move that runs are computed the same way from the same checks.
    """
    point = _POINTS_BY_NAME.get(point_name or "")
    if point is None:
        raise point_moves.PointMoveError("Unknown point.")
    if not point["taught"]:
        raise point_moves.PointMoveError(f"{point['label']} is not taught on the controller yet.")
    current, zerozero = _live_move_poses()
    try:
        target = zerozero if point["name"] == "zerozero" else robot.teach_point_pose(point["name"])
    except Exception as exc:
        raise point_moves.PointMoveError(str(exc)) from exc
    # The Liberty spot may sit off the bed, below zerozero.
    min_z = (liberty_test.MIN_Z_REL_MM if point["name"] in liberty_test.POINT_NAMES
             else point_moves.MIN_Z_REL_MM)
    plan = point_moves.plan_move(point["name"], mode, current, zerozero, target, min_z_rel=min_z)
    _check_base_keepout(plan, point["label"])
    return point, plan

def _check_base_keepout(plan, what):
    """Refuse a host move whose target or level travel enters the base no-go zone."""
    try:
        base_keepout.check_point(plan.target[0], plan.target[1], what)
        base_keepout.check_move(plan.start[:2], plan.target[:2], f"The level move to {what}")
    except ValueError as exc:
        raise point_moves.PointMoveError(str(exc)) from exc

def _live_move_poses():
    """The head's pose and zerozero's, read fresh for a host move. Raises PointMoveError.

    Every host move plans its legs from these, after the same refusals.
    """
    if job.snapshot().active:
        raise point_moves.PointMoveError("A job is running — stop the active job first.")
    if not robot.get_universal_state().commands_available:
        raise point_moves.PointMoveError("The robot isn't accepting commands right now.")
    try:
        tool, wobj = robot.active_tool_wobj()
        if (tool, wobj) != (point_moves.MOVE_TOOL, point_moves.MOVE_WOBJ):
            raise point_moves.PointMoveError(
                f"The controller has tool {tool} / wobj {wobj} active; point moves need "
                f"tool {point_moves.MOVE_TOOL} / wobj {point_moves.MOVE_WOBJ}. "
                "Select them on the pendant first."
            )
        return robot.jog_pose(), robot.teach_point_pose("zerozero")
    except point_moves.PointMoveError:
        raise
    except Exception as exc:
        raise point_moves.PointMoveError(str(exc)) from exc

@app.route("/ui/points/plan")
def ui_points_plan():
    """The planned legs for the confirm modal, so the operator sees the distances first."""
    try:
        point, plan = _plan_point_move(request.args.get("point"), "to")
        return render_template("partials/points_plan.html", point=point, plan=plan, error=None,
                               speeds=(point_moves.TRAVEL_SPEED_PCT, point_moves.DESCEND_SPEED_PCT))
    except point_moves.PointMoveError as exc:
        return render_template("partials/points_plan.html", point=None, plan=None, error=str(exc))

@app.route("/ui/points/move", methods=["POST"])
def ui_points_move():
    """Send the TCP to a named point: straight up, level, then straight down (see point_moves)."""
    title = "Move to Point"
    try:
        point, plan = _plan_point_move(request.form.get("point"), request.form.get("mode", ""))
    except point_moves.PointMoveError as exc:
        return render_template("partials/command_result.html", ok=False, title=title,
                               payload={"error": str(exc)})
    if not (plan.do_lift or plan.do_travel or plan.do_descend):
        return render_template("partials/command_result.html", ok=True, title=title,
                               payload={"message": f"Already above {point['label']}"})
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".lua", delete=False, encoding="utf-8") as tf:
            tf.write(point_moves.build_program(plan))
            tmp_path = tf.name
        try:
            robot.upload_and_run(tmp_path)
            where = "to" if plan.mode == "to" else "above"
            ok, payload = True, {"message": f"Moving {where} {point['label']}"}
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
    except Exception as e:
        ok, payload = False, {"error": str(e)}
    return render_template("partials/command_result.html", ok=ok, title=title, payload=payload)

@app.route("/ui/points/stop", methods=["POST"])
def ui_points_stop():
    """Stop whatever is moving. A stop never refuses: a running job is stopped through
    the job manager so it finalizes, as the diagnostics Stop does."""
    try:
        try:
            job.stop()
        except JobError:
            robot.stop_program()
        ok, payload = True, {}
    except Exception as e:
        ok, payload = False, {"error": str(e)}
    return render_template("partials/command_result.html", ok=ok, title="Stop", payload=payload)

# ---------------------------------------------------------------------------
# Liberty Test (Admin): liberty_air → liberty_ground → fire DO0 → liberty_air,
# N times, through the job manager (programs/liberty_test.lua). Live or Dry is
# picked for every run. The Liberty gun sends nothing back, so there is no DI
# check. Settings live in liberty_test.json (backend/liberty_test.py).
# ---------------------------------------------------------------------------

@app.route("/operator/liberty-test")
def liberty_test_page():
    return render_template(
        "liberty_test.html", page_title="Liberty Test",
        settings=liberty_test.load(), limits=liberty_test,
        air=_POINTS_BY_NAME[liberty_test.AIR_POINT],
    )

@app.route("/ui/liberty/points")
def ui_liberty_points():
    """Whether both Liberty points read back from the controller. Loaded after
    the page, so an unreachable robot never holds up the page itself."""
    # Same refusals as every other host read: never queue behind a running
    # job (XML-RPC is down for a force op) or a link that isn't taking commands.
    if job.snapshot().active or not robot.get_universal_state().commands_available:
        rows = [{"name": name, "ok": False, "pose": None,
                 "error": "not checked while a job runs or the robot isn't taking commands"}
                for name in liberty_test.POINT_NAMES]
        return render_template("partials/liberty_points.html", rows=rows)
    rows = []
    for name in liberty_test.POINT_NAMES:
        try:
            pose = robot.teach_point_pose(name)
            rows.append({"name": name, "ok": bool(pose) and len(pose) >= 6,
                         "pose": pose, "error": None})
        except Exception as exc:
            rows.append({"name": name, "ok": False, "pose": None, "error": str(exc)})
    return render_template("partials/liberty_points.html", rows=rows)

@app.route("/ui/liberty/save", methods=["POST"])
def ui_liberty_save():
    title = "Liberty Test Settings"
    try:
        settings = liberty_test.LibertySettings(
            speed=request.form.get("speed", ""),
            settle_ms=request.form.get("settle_ms", ""),
            after_fire_ms=request.form.get("after_fire_ms", ""),
            cycles=request.form.get("cycles", ""),
        )
        liberty_test.save(settings)
    except (ValueError, OSError) as e:
        return render_template("partials/command_result.html", ok=False, title=title,
                               payload={"error": str(e)})
    resp = make_response(render_template(
        "partials/command_result.html", ok=True, title=title,
        payload={"summary": f"{settings.speed}% speed, settle {settings.settle_ms} ms, "
                            f"after fire {settings.after_fire_ms} ms, {settings.cycles} cycles"},
    ))
    resp.headers["X-Liberty-Saved"] = "1"
    return resp

@app.route("/ui/liberty/start", methods=["POST"])
def ui_liberty_start():
    """Load and start a Liberty test. Live or Dry has no default; cycles come
    from the start modal, the motion settings from the saved settings."""
    title = "Liberty Test"
    arm_mode = (request.form.get("arm_mode") or "").strip().lower()
    if arm_mode not in ARM_MODES:
        return render_template("partials/command_result.html", ok=False, title=title,
                               payload={"error": "Choose Live or Dry for this run."})
    try:
        cycles = liberty_test.parse_cycles(request.form.get("cycles", ""))
    except ValueError as e:
        return render_template("partials/command_result.html", ok=False, title=title,
                               payload={"error": str(e)})
    settings = liberty_test.load()
    try:
        job.load(
            liberty_test.PART_ID, liberty_test.PART_NAME, [], cycles,
            arm_mode=arm_mode,
            di_check=False,
            kind="liberty_test",
            gate_mode="none",
            liberty={"speed": settings.speed, "settle_ms": settings.settle_ms,
                     "after_fire_ms": settings.after_fire_ms},
        )
        job.start()
        ok, payload = True, {"summary": f"{arm_mode.capitalize()} Liberty test launched, {cycles} cycles"}
    except JobError as exc:
        ok, payload = False, {"error": str(exc)}
    except Exception as e:
        ok, payload = False, {"error": str(e)}
    return render_template("partials/command_result.html", ok=ok, title=title, payload=payload)

@app.route("/operator/tcp-calibrate")
def tcp_calibrate_page():
    return render_template("tcp_calibrate.html", page_title="Tool Calibration")

def _tcp_render():
    with _tcp_lock:
        pts = set(_tcp_calib["points_recorded"])
        state = dict(_tcp_calib)
    return render_template(
        "partials/tcp_calibrate_steps.html",
        points_recorded=pts,
        drag_point=state["drag_point"],
        all_recorded=len(pts) == 4,
        drag_error=state["drag_error"],
        record_error=state["record_error"],
        apply_error=state["apply_error"],
        applied=state["applied"],
        tcp_offset=state["tcp_offset"] or [0.0] * 6,
    )

@app.route("/ui/tcp-calibrate/status")
def ui_tcp_calibrate_status():
    return _tcp_render()

@app.route("/ui/tcp-calibrate/enable-drag", methods=["POST"])
def ui_tcp_calibrate_enable_drag():
    point = int(request.form.get("point", 0))
    try:
        robot.tcp_enable_drag()
        with _tcp_lock:
            _tcp_calib["drag_point"] = point
            _tcp_calib["drag_error"] = None
    except Exception as e:
        with _tcp_lock:
            _tcp_calib["drag_point"] = None
            _tcp_calib["drag_error"] = str(e)
    return _tcp_render()

@app.route("/ui/tcp-calibrate/record-point", methods=["POST"])
def ui_tcp_calibrate_record_point():
    point = int(request.form.get("point", 0))
    try:
        robot.tcp_record_point(point)
        with _tcp_lock:
            _tcp_calib["points_recorded"].add(point)
            _tcp_calib["drag_point"] = None
            _tcp_calib["record_error"] = None
    except Exception as e:
        with _tcp_lock:
            _tcp_calib["drag_point"] = None
            _tcp_calib["record_error"] = str(e)
    return _tcp_render()

@app.route("/ui/tcp-calibrate/apply", methods=["POST"])
def ui_tcp_calibrate_apply():
    try:
        # tool slot 2 — the id every production Lua program (WeldFlex.lua, single_shot.lua) reads.
        tcp_offset = robot.tcp_compute_and_apply(tool_id=2)
        with _tcp_lock:
            _tcp_calib["applied"] = True
            _tcp_calib["tcp_offset"] = tcp_offset
            _tcp_calib["apply_error"] = None
    except Exception as e:
        with _tcp_lock:
            _tcp_calib["apply_error"] = str(e)
    return _tcp_render()

@app.route("/ui/tcp-calibrate/reset", methods=["POST"])
def ui_tcp_calibrate_reset():
    with _tcp_lock:
        _tcp_calib.update({
            "points_recorded": set(),
            "drag_point": None,
            "drag_error": None,
            "record_error": None,
            "apply_error": None,
            "applied": False,
            "tcp_offset": None,
        })
    return _tcp_render()

# XJC X-6A-XD80-H28, 200 N / 5 N·m variant — force-axis full scale.
# Used only to give the readout a sense of scale; it does not limit anything.
FT_FZ_FULL_SCALE_N = 200.0
FT_WARN_FRAC = 0.70
FT_CRIT_FRAC = 0.90
N_TO_LBF = 0.2248089
# Tool-frame Z points out of the flange, so pressing the tool against the work
# reads as a negative Fz reaction (observed live 2026-07-28). Operators expect
# "pressing = positive", so the readout flips it. Display-only — ft_read()
# still returns the sensor's native sign.
FT_FZ_DISPLAY_SIGN = -1.0


@app.route("/ui/ft/inspect", methods=["POST"])
def ui_ft_inspect():
    if job.snapshot().active:
        return render_template(
            "partials/ft_setup_status.html", ok=False,
            error="Stop the active job before inspecting F/T setup.",
        )
    try:
        config = robot.ft_config()
        compensation = robot.ft_compensation()
        return render_template(
            "partials/ft_setup_status.html", ok=True,
            config=config, compensation=compensation,
        )
    except Exception as e:
        return render_template("partials/ft_setup_status.html", ok=False, error=str(e))

@app.route("/ui/ft/reading")
def ui_ft_reading():
    try:
        reading = robot.ft_read()
        if reading["fz"] is None:
            raise ValueError("Force data is unavailable or stale")
        fz = reading["fz"] * FT_FZ_DISPLAY_SIGN
        frac = min(abs(fz) / FT_FZ_FULL_SCALE_N, 1.0)
        if frac >= FT_CRIT_FRAC:
            level = "crit"
        elif frac >= FT_WARN_FRAC:
            level = "warn"
        else:
            level = "ok"
        return render_template(
            "partials/ft_reading.html", ok=True, active=reading["active"],
            lbf=fz * N_TO_LBF, fz_n=fz, pct=round(frac * 100), level=level,
            sign="pos" if fz >= 0 else "neg", source=reading["source"],
            age_s=reading["age_s"],
        )
    except Exception as e:
        # Polled 3x/sec — render the same shape with placeholder values so a
        # transient failure doesn't collapse the layout out from under the operator.
        return render_template(
            "partials/ft_reading.html", ok=False, error=str(e), active=False,
            lbf=None, fz_n=None, pct=0, level="ok", sign="pos", source=None,
            age_s=None,
        )

@app.route("/ui/ft/value")
def ui_ft_value():
    """Just the operator home page's force figure, polled fast. Pure cache read.

    The Current Job panel only re-renders every 750 ms / 3 s; this keeps its
    force number live between those swaps without re-rendering the panel.
    """
    try:
        fz = robot.ft_read()["fz"]
    except Exception:
        fz = None
    text = "—" if fz is None else f"{fz * FT_FZ_DISPLAY_SIGN * N_TO_LBF:+.1f} lbf"
    return Response(text, mimetype="text/plain", headers={"Cache-Control": "no-store"})

@app.route("/ui/ft/stream")
def ui_ft_stream():
    """Push cached force readings without consuming the robot command queue."""
    if not _force_stream_slots.acquire(blocking=False):
        return Response(status=429, headers={"Retry-After": "2"})

    released = False

    def release():
        nonlocal released
        if not released:
            released = True
            _force_stream_slots.release()

    def readings():
        try:
            yield "retry: 2000\n\n"
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                yield "data: " + json.dumps({"html": ui_ft_reading()}) + "\n\n"
                time.sleep(0.1)
        finally:
            release()

    response = Response(
        stream_with_context(readings()), mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"},
    )
    response.call_on_close(release)
    return response

# ---------------------------------------------------------------------------
# Weld test — one stud, one pass of programs/weld.lua.
#
# A bring-up tool, not part of the operator's production path. weld.lua is a
# sub-process that WeldFlex.lua does not call yet (see docs/ARCHITECTURE.md), so
# this section is the only way it gets exercised on hardware in the meantime. It
# uploads weld.lua alongside a generated single-point harness and runs the
# harness; weld.lua on its own would just fault on its input contract.
#
# The controller gives Python no way to read a Lua print() — there is no such
# call anywhere in the SDK — so "feedback" here is what can genuinely be observed
# over RPC: program state, the executing line, contact force, and the
# stud-on-work input. The page turns those samples into a trace.
# ---------------------------------------------------------------------------

WELD_TEST_POLL_MS = int(os.getenv("WELDFLEX_WELD_TEST_POLL_MS", "400"))
# Idle sampling still costs robot I/O, so back off hard when nothing is running.
WELD_TEST_IDLE_POLL_MS = int(os.getenv("WELDFLEX_WELD_TEST_IDLE_POLL_MS", "1200"))
WELD_TEST_STARTUP_GRACE_S = 3.0
# The two weld interlock inputs, and they are not interchangeable:
#   DI1 — stud on work: continuity welder -> work surface -> gun.
#   DI0 — ready / caps at charge: the welder itself is able to fire.
# These must match DI_STUD_ON_WORK and DI_WELD_READY in programs/weld.lua. Nothing
# enforces that across the language boundary, so they are changed together;
# tests/test_lua_builder.py asserts the pair still agrees.
WELD_STUD_DI = int(os.getenv("WELDFLEX_WELD_STUD_DI", "1"))
WELD_READY_DI = int(os.getenv("WELDFLEX_WELD_READY_DI", "0"))
# DO1 — stud feeder advance. Same language-boundary problem as the two DIs above:
# this is a third copy of a number weld.lua owns as DO_FEED, so the same test
# asserts they agree. The pulse width is deliberately *not* weld.lua's 1 s feed
# pulse — this is the operator's manual nudge from /operator/single-shot, not the
# program's feed cycle.
FEED_DO = int(os.getenv("WELDFLEX_FEED_DO", "1"))
FEED_PULSE_S = float(os.getenv("WELDFLEX_FEED_PULSE_S", "0.25"))
# The controller answers FT_GetForceTorqueRCS with 14 ("interface execution
# failed") the whole time a force-control move — weld.lua's FT_FindSurface —
# owns the sensor (observed live 2026-07-28). While a program is running that
# is expected, not a fault; the page shows it as "sensor busy". The same code
# also appears when a latched controller fault blocks all reads, but that case
# surfaces through fault_main, which outranks the busy note in the template.
FT_RPC_BUSY_CODE = 14

# Controller system variables weld.lua's pub() writes to. This is the only channel
# that reports from inside a running Lua program — see weld_probe. Hand-kept in
# sync with the SV_* constants in programs/weld.lua the same way the DI numbers
# above are; tests/test_lua_builder.py asserts the two sides still agree.
WELD_SV_PHASE = 1        # phase code
WELD_SV_LAST_RET = 2     # raw return of the last FT_* instruction
WELD_SV_PRESS_Z0 = 3     # base-frame tool Z at contact, mm
WELD_SV_PRESS_TRAVEL = 4 # travel the press achieved, mm (only set if it finished)
WELD_SV_PRESS_GUARD = 5  # which collision-threshold instruction the press got
WELD_SV_STUD_ON_WORK = 6 # DI1 level, published by weld.lua's controller-side GetDI
WELD_SV_WELD_READY = 7   # DI0 level, published by weld.lua's controller-side GetDI
WELD_SV_PRESS_LBF = 8    # press target this run used, lbf — the force-ladder rung

# weld.lua's PRESS_MAX_MM — the travel FT_LinInsertion is allowed past contact.
# Mirrored here so the page can show travel against its budget. That reading
# separates the two ways the press can fail: settling near the ~13 mm the chuck
# spring needs for 20 lbf means the regulator had real force to work with, while
# running all the way to the budget means it was driving blind and weld.lua's
# FTC_SENSOR_NUM is wrong. Changed together with programs/weld.lua.
#
# It is NOT what ends the run. Tripling this between the two 2026-07-29 press runs
# left the axis-3 collision fault landing in the same place, which is what ruled
# the travel abort out — see _WELD_GUARD_CODES.
WELD_PRESS_MAX_MM = 60.0
# How close to the budget counts as "hit the limit" on the page, in mm.
WELD_PRESS_LIMIT_EPS_MM = 1.0

# Mirrors the PH_* constants in programs/weld.lua. Nothing enforces that across
# the language boundary, so the two tables are changed together.
_WELD_PHASES = {
    10: "entered",
    20: "search: approaching",
    21: "search: contact",
    30: "press: force control on",
    31: "press: driving in",
    32: "press: holding",
    33: "press: held",
    40: "weld",
    50: "retracting",
    60: "done",
}

# weld.lua's fault codes are 90 + the beacon site, so they decode as a group.
_WELD_FAULT_BASE = 90
_WELD_FAULT_SITES = {
    1: "FT_FindSurface refused the approach",
    4: "DI1 (stud on work) not active",
    5: "FT_LinInsertion refused the press",
    9: "FT_Control unavailable or refused",
    10: "DI1 dropped before the weld pulse",
    11: "DI0 (caps at charge) never came up",
}

# weld.lua cannot write nil to a numeric system variable, so it encodes the
# return value it most wants to report. See RET_NIL / RET_NON_NUM there.
#
# A value shown here is NOT necessarily an error. FAIRINO's error-code table (SDK
# manual 2.5) is -7..-1, 0 = success, then 3..207 — it contains no 1 and no 2. So
# the 1 this firmware returns from FT_FindSurface after a successful search is
# outside the error space entirely; weld.lua's ftRefused() only faults on
# negatives and values >= 3, and that is the rule to keep the two sides agreeing.
_WELD_RET_CODES = {
    -999: "nil (no return value)",
    -998: "non-numeric",
    1: "1 (contact, not an error)",
}

# Mirrors the GUARD_* constants in programs/weld.lua's pressCollisionGuard().
#
# The controller scores a collision as a force on a 0-100 N scale (FR Lua manual
# 3.3.9: "1~100% corresponds to 0~100N"), and weld.lua presses to 88.96 N — 89% of
# it, held. So a correct 20 lbf press and a crash are the same signal to the
# joint-torque monitor, which is what killed both 2026-07-29 runs on a resettable
# axis-3 fault. weld.lua now widens the monitor for the press window only, and
# publishes here which instruction actually took, because neither has ever been
# called on this cell. If the press faults again this is the first thing to read:
# "not applied" means the fix never ran, anything else means it ran and was not
# enough.
_WELD_GUARD_CODES = {
    0: "released",
    1: "custom thresholds",
    2: "custom + level",
    3: "level only",
    4: "not needed at this force",
    9: "not applied",
}


_WELD_GUARD_NOT_APPLIED = 9

# The codes that mean collision detection was genuinely modified for the press.
# Everything outside this set left the monitor at whatever the pendant configured.
_WELD_GUARD_APPLIED_CODES = frozenset({1, 2, 3})


def _weld_guard_state(value: float | None) -> dict | None:
    """Which collision-threshold instruction weld.lua got for the press.

    `applied` is carried separately from the label so the page can call out the
    one reading that means the fix never ran, rather than the template having to
    match on wording.
    """
    if value is None:
        return None
    code = int(value)
    return {
        "label": _WELD_GUARD_CODES.get(code, f"unknown ({code})"),
        # True only when collision detection was actually changed. Code 4 reports
        # a guard that declined — the press target was below weld.lua's
        # PRESS_GUARD_MIN_N, so detection was deliberately left alone. That is a
        # different answer from 9 ("the instruction does not exist"), but it is
        # equally not a guard that ran, and a faulted press at code 4 is telling
        # you the rung was low enough that the monitor was never the suspect.
        "applied": code in _WELD_GUARD_APPLIED_CODES,
    }


def _weld_phase_label(code: float | None) -> str | None:
    """Human label for weld.lua's phase code, or None if nothing has published."""
    if code is None:
        return None
    code = int(code)
    if code >= _WELD_FAULT_BASE:
        site = code - _WELD_FAULT_BASE
        return f"FAULT: {_WELD_FAULT_SITES.get(site, f'site {site}')}"
    return _WELD_PHASES.get(code, f"unknown ({code})")


def _weld_ret_label(value: float | None) -> str | None:
    """Human label for the last FT_* return value weld.lua published.

    Worth showing on its own row: the FR Lua manual documents every FT_*
    instruction as returning null, but this file's history claims a live run saw
    a success code. Whichever this shows is the answer.
    """
    if value is None:
        return None
    code = int(value)
    return _WELD_RET_CODES.get(code, str(code))


def _weld_di_level(value: float | None) -> int | None:
    """A controller-published DI level, with -1/unset kept visibly unknown."""
    if value in (0, 1):
        return int(value)
    return None


def _weld_press_travel(z0: float | None, final: float | None,
                       tcp_z: float | None) -> dict | None:
    """How far the press has driven since contact, against its budget.

    weld.lua cannot read force at all — controller Lua has no force-read
    instruction — so travel against the known ~1.5 lbf/mm chuck spring is the
    available proxy for what the press is doing while RPC force reads are refused.
    A press that settles near 13 mm was regulating on real force; one that runs to
    the budget was driving blind, which points at weld.lua's FTC_SENSOR_NUM rather
    than at anything here.

    Two sources, in order:
      * `final` (s_var_4) is the travel weld.lua measured itself once
        FT_LinInsertion returned. Authoritative, but it only exists if the
        insertion COMPLETED — an aborted press never publishes it.
      * otherwise, `z0` (s_var_3, published before the press began) differenced
        against the tool Z sampled this tick. Live during the press, and still
        correct after the program was killed mid-insertion, which is exactly the
        case worth diagnosing.

    Both are base-frame Z deltas, not tool-frame insertion distance. They are the
    same number here only because this cell presses along base -Z; the template
    labels it as what it is.

    weld.lua zeroes both slots at the top of each stud, so 0.0 means "no press
    yet this run" rather than a stale reading — hence z0 == 0 is treated as unset.
    """
    if final:
        travel, live = float(final), False
    elif z0 and tcp_z is not None:
        travel, live = float(z0) - float(tcp_z), True
    else:
        return None
    return {
        "mm": travel,
        "max_mm": WELD_PRESS_MAX_MM,
        "live": live,
        "at_limit": travel >= WELD_PRESS_MAX_MM - WELD_PRESS_LIMIT_EPS_MM,
    }


_weld_test: dict = {
    "last_run": None,
    "armed": False,
    # Not 0,0 — the taught zerozero point itself is not a usable test target, and
    # an operator who taps Start on a freshly loaded page should get a move to
    # clear space rather than a press at the origin.
    "weld_x": 100.0,
    "weld_y": 100.0,
    # None = press at weld.lua's production 20 lbf. Remembered between runs so
    # walking the ladder up does not mean retyping the rung every time, but never
    # defaulted to a value — a blank field has to mean "full force" only because
    # that is what weld.lua does, not because this page prefilled it.
    "press_lbf": None,
    "error": None,
    "hint_on": False,
    "hint_started_ts": None,
}
_weld_test_lock = threading.Lock()


def _weld_test_toast(ok: bool, title: str, payload: dict):
    return render_template("partials/command_result.html", ok=ok, title=title, payload=payload)


# Idle: just the two interlock levels. Each slot is its own GetSysVarValue RPC
# inside the sample, and nothing else changes while no program is running.
_WELD_SV_IDLE = (WELD_SV_PHASE, WELD_SV_STUD_ON_WORK, WELD_SV_WELD_READY)
_WELD_SV_RUNNING = (
    WELD_SV_PHASE,
    WELD_SV_LAST_RET,
    WELD_SV_PRESS_Z0,
    WELD_SV_PRESS_TRAVEL,
    WELD_SV_PRESS_GUARD,
    WELD_SV_STUD_ON_WORK,
    WELD_SV_WELD_READY,
    WELD_SV_PRESS_LBF,
)


def _start_weld_telemetry(interval_ms: int, slots: tuple[int, ...] = _WELD_SV_IDLE) -> None:
    """Retime the sampler behind the weld-test readout.

    `slots` is widened to `_WELD_SV_RUNNING` while a test is actually running, so
    the press diagnostics cost robot I/O only for the seconds they are meaningful.
    The tables that decode them (`_WELD_PHASES`, `_WELD_GUARD_CODES` and their
    label helpers) mirror constants in programs/weld.lua, and a test asserts the
    two sides agree.
    """
    robot.start_weld_telemetry(
        WELD_STUD_DI,
        WELD_READY_DI,
        slots,
        interval_s=interval_ms / 1000.0,
    )





def _connection_snapshot() -> dict:
    """Shape the link snapshot for the connection chips.

    Pure cache read from UniversalRobotState.
    """
    ustate = robot.get_universal_state()
    snap = robot.snapshot()
    detail = None
    if ustate.state == "connected" and ustate.busy:
        detail = ustate.busy_label
    elif ustate.state == "connecting" and snap.attempts > 1:
        detail = f"attempt {snap.attempts}"
    elif ustate.state == "telemetry":
        detail = "no commands"
    elif ustate.state == "degraded":
        age = snap.age_s()
        detail = f"{age:.0f}s ago" if age is not None else "no reply"
    elif ustate.state == "disconnected":
        detail = "manual"

    return {
        "state": ustate.state,
        "online": ustate.connected,
        "busy": ustate.busy,
        "detail": detail,
        "program_state": ustate.program_state,
        "ip": snap.ip,
        "error": snap.last_error,
        "force_lbf": ustate.fz_lbf,
        "target_press_lbf": ustate.target_press_lbf,
        "fault": _fault_view(ustate),
    }


def _fault_view(ustate) -> dict:
    """What the header's State chip and the fault modal show. Pure cache read.

    `status` is one of:
      "estop"   — E-stop engaged. Reset is refused until it is released.
      "fault"   — a controller fault or alarm code is set.
      "clear"   — a live source answered and reported no fault.
      "unknown" — no source could answer; a blank code here proves nothing.
    """
    if ustate.emergency_stop:
        status = "estop"
    elif ustate.has_fault:
        status = "fault"
    elif ustate.fault_known:
        status = "clear"
    else:
        status = "unknown"

    code = None
    if ustate.fault_main:
        code = f"{ustate.fault_main}/{ustate.fault_sub or 0}"
    text = fault_codes.describe(ustate.fault_main, ustate.fault_sub)

    reset_blocker = None
    if not ustate.commands_available:
        reset_blocker = "Commands unavailable — the robot is not accepting commands right now."
    elif ustate.emergency_stop:
        reset_blocker = "Release the E-stop first."

    return {
        "status": status,
        "code": code,
        "main": ustate.fault_main,
        "sub": ustate.fault_sub,
        "label": ustate.fault_label,
        "description": text.description if text else None,
        "category": text.category if text else None,
        "resettable": text.resettable if text else None,
        "source": ustate.fault_source,
        "program_state": ustate.program_state,
        "can_reset": reset_blocker is None,
        "reset_blocker": reset_blocker,
        "last_reset_age_s": robot.last_reset_age_s(),
    }


@app.route("/ui/connection")
def ui_connection():
    return render_template("partials/connection_chips.html", snapshot=_connection_snapshot())


@app.route("/ui/fault/status")
def ui_fault_status():
    """Body of the header's fault modal, polled while it is open. Cache read only."""
    return render_template(
        "partials/fault_panel.html", fault=_fault_view(robot.get_universal_state())
    )


@app.route("/ui/fault/reset", methods=["POST"])
def ui_fault_reset():
    """Operator Reset from the header fault modal. Same guarded verb as Diagnostics."""
    return _reset_errors_result()


def _reset_errors_result():
    try:
        robot.reset_errors()
        log.info("controller fault reset sent by operator")
        ok, payload = True, {}
    except Exception as e:
        log.warning("controller fault reset refused/failed: %s", e)
        ok, payload = False, {"error": str(e)}
    return render_template("partials/command_result.html", ok=ok, title="Reset Errors", payload=payload)


@app.route("/ui/connection/connect", methods=["POST"])
def ui_connection_connect():
    try:
        robot.connect()
        ok, payload = True, {"address": robot.robot_ip}
    except Exception as e:
        ok, payload = False, {"error": str(e)}
    return render_template("partials/command_result.html", ok=ok, title="Connect", payload=payload)


@app.route("/ui/connection/disconnect", methods=["POST"])
def ui_connection_disconnect():
    try:
        robot.disconnect()
        ok, payload = True, {"note": "Reconnect is manual until Connect is pressed."}
    except Exception as e:
        ok, payload = False, {"error": str(e)}
    return render_template("partials/command_result.html", ok=ok, title="Disconnect", payload=payload)

@app.route("/operator/settings/diagnostics")
def robot_diagnostics_page():
    return render_template("robot_diagnostics.html", page_title="Robot Diagnostics",
                           status_interval_ms=int(os.getenv("WELDFLEX_STATUS_INTERVAL_MS", "1000")))

@app.route("/operator/robot-diagnostics")
def robot_diagnostics_old_url():
    # Diagnostics moved under Settings (2026-10-02); old bookmarks still land.
    return redirect("/operator/settings/diagnostics")

@app.route("/ui/diagnostics")
def ui_diagnostics():
    """The Robot Diagnostics card: the two channels, program, fault, IO and force.

    Condensed 2026-10-02 to what an operator or tech acts on. Link internals,
    the feed-vs-XML-RPC table and frame integrity are still served, unlinked,
    by /ui/diagnostics/feed. Every value is a cache read, so polling this costs
    no robot I/O.
    """
    ustate = robot.get_universal_state()
    status = robot.diagnostics()
    feed = robot.feed_snapshot()
    stats = robot.feed_stats()
    fresh = feed.is_fresh()
    return render_template(
        "partials/diagnostics_summary.html",
        ustate=ustate,
        status=status,
        stats=stats,
        feed_fresh=fresh,
        fault=_fault_view(ustate),
        robot_mode=f8.ROBOT_MODES.get(feed.robot_mode) if fresh else None,
        trigger_do=feed.do(0) if fresh else None,
        feeder_do=feed.do(1) if fresh else None,
        ft_active=feed.ft_active if fresh else None,
        stud_di=WELD_STUD_DI,
        ready_di=WELD_READY_DI,
    )

def _feed_compare_rows(feed, rpc) -> list[dict]:
    """The four signals the 8083 feed is slated to take over, side by side.

    Only `robot.snapshot()` is used for the XML-RPC column — it is a pure cache
    read. `get_universal_state()` would be richer but calls `ft_read()`, which
    falls back to a real XML-RPC round trip whenever the force cache is stale,
    and adding a controller call to a once-a-second panel is the exact load this
    whole change exists to remove.
    """
    def norm_fault(value):
        # ConnSnapshot normalises "no fault" to None; the frame reports 0.
        return None if not value else value

    rows = [
        ("Program state",
         f8.PROGRAM_STATES.get(feed.program_state), ROBOT_STATE_MAP.get(rpc.program_state_raw)),
        ("Current line", feed.current_line, rpc.current_line),
        ("Fault main", norm_fault(feed.fault_main), norm_fault(rpc.fault_main)),
        ("Fault sub", norm_fault(feed.fault_sub), norm_fault(rpc.fault_sub)),
    ]
    out = []
    for label, feed_value, rpc_value in rows:
        # Only claim agreement when both sides actually reported something.
        both = feed_value is not None and rpc_value is not None
        out.append({
            "label": label,
            "feed": feed_value,
            "rpc": rpc_value,
            "agrees": (feed_value == rpc_value) if both else None,
        })
    return out


@app.route("/ui/diagnostics/feed")
def ui_diagnostics_feed():
    """Read-only view of the port-8083 status stream.

    State, line and fault codes now come from the feed; force and DI still do
    not. This panel is how the remaining signals get proven before they move —
    it shows every parsed field beside the XML-RPC value it would replace, plus
    the frame-integrity counters. Purely observational: it performs no robot I/O
    of its own, reading the feed's cached frame the same way every other panel
    reads cache. That is what makes it safe to poll during a live run, and what
    `tools/feed_continuity.py` relies on.

    No page mounts it since the diagnostics page was condensed (2026-10-02). It
    stays because feed_continuity.py scrapes this panel's text; open the URL
    directly for the full feed view.
    """
    feed = robot.feed_snapshot()
    stats = robot.feed_stats()
    return render_template(
        "partials/feed_readout.html",
        feed=feed,
        stats=stats,
        rows=_feed_compare_rows(feed, robot.snapshot()),
        age_s=feed.age_s(),
        fresh=feed.is_fresh(),
        expected_len=f8.EXPECTED_DATA_LEN,
        mode_label=f8.ROBOT_MODES.get(feed.robot_mode),
        error_label=f8.ERROR_CODES.get(feed.get("error_code")),
        stud_di=WELD_STUD_DI,
        ready_di=WELD_READY_DI,
    )


@app.route("/ui/diagnostics/reset-errors", methods=["POST"])
def ui_diagnostics_reset_errors():
    return _reset_errors_result()

@app.route("/ui/diagnostics/stop-program", methods=["POST"])
def ui_diagnostics_stop_program():
    """Raw controller stop, independent of whether the job manager owns the program.

    Prefers `job.stop()` so an active job is finalized rather than left reporting
    "running" against a stopped program; falls back to the bare verb when there is
    no job — a program can be started from the teach pendant too.
    """
    try:
        try:
            job.stop()
        except JobError:
            robot.stop_program()
        ok, payload = True, {}
    except Exception as e:
        ok, payload = False, {"error": str(e)}
    return render_template("partials/command_result.html", ok=ok, title="Stop Program", payload=payload)

@app.route("/ui/diagnostics/reconnect", methods=["POST"])
def ui_diagnostics_reconnect():
    try:
        robot.reconnect()
        ok, payload = True, {}
    except Exception as e:
        ok, payload = False, {"error": str(e)}
    return render_template("partials/command_result.html", ok=ok, title="Reconnect", payload=payload)

@app.route("/operator/settings")
def settings():
    return render_template("settings.html", page_title="Settings")

@app.route("/operator/settings/wifi")
def settings_wifi():
    return render_template("settings_wifi.html", page_title="Wi-Fi")

@app.route("/operator/settings/hotspot")
def settings_hotspot():
    return render_template("settings_hotspot.html", page_title="Hotspot")

# ── Wi-Fi and Hotspot cards (Settings → Wi-Fi, Settings → Hotspot) ────────────
# backend/wifi.py does the work and owns the rule that the robot's eth0 link is
# never touched. Routes follow the in-state inline-error convention: every
# action re-renders the whole card, with any error shown inside it. The two
# cards share one radio, so each page's actions re-render that page's card.

def _wifi_card(error="", rescan="no", template="partials/wifi_card.html"):
    op = wifi.operation()
    # No scan while a connect is in progress: it can disturb the association.
    st = wifi.status(robot.robot_ip, rescan="no" if op.running else rescan)
    return render_template(template, wifi=st, op=op, port=PORT,
                           error=error or st.error, job_active=job.snapshot().active)

def _hotspot_card(error=""):
    return _wifi_card(error=error, template="partials/hotspot_card.html")

def _wifi_refusal():
    # The robot link does not depend on Wi-Fi, but a network change is not something
    # to do in the middle of a weld, so it waits until the job is idle.
    if job.snapshot().active:
        return "A job is running. Change Wi-Fi when the job is finished or cleared."
    return ""

@app.route("/ui/wifi/card")
def ui_wifi_card():
    rescan = "yes" if request.args.get("rescan") == "1" else "auto"
    return _wifi_card(rescan=rescan)

@app.route("/ui/wifi/connect", methods=["POST"])
def ui_wifi_connect():
    error = _wifi_refusal()
    if not error:
        try:
            wifi.start_connect(request.form.get("ssid", ""), request.form.get("password", ""),
                               request.form.get("hidden") == "1", robot.robot_ip)
        except wifi.WifiError as exc:
            error = str(exc)
    return _wifi_card(error=error)

@app.route("/ui/wifi/forget", methods=["POST"])
def ui_wifi_forget():
    error = _wifi_refusal()
    if not error:
        try:
            wifi.forget(request.form.get("ssid", ""))
        except wifi.WifiError as exc:
            error = str(exc)
    return _wifi_card(error=error)

@app.route("/ui/wifi/radio-on", methods=["POST"])
def ui_wifi_radio_on():
    error = ""
    try:
        wifi.radio_on()
    except wifi.WifiError as exc:
        error = str(exc)
    if request.args.get("card") == "hotspot":
        return _hotspot_card(error=error)
    return _wifi_card(error=error, rescan="yes")

@app.route("/ui/wifi/hotspot/card")
def ui_wifi_hotspot_card():
    return _hotspot_card()

@app.route("/ui/wifi/hotspot/start", methods=["POST"])
def ui_wifi_hotspot_start():
    error = _wifi_refusal()
    if not error:
        try:
            wifi.start_hotspot(request.form.get("ssid", ""), request.form.get("password", ""),
                               robot.robot_ip)
        except wifi.WifiError as exc:
            error = str(exc)
    return _hotspot_card(error=error)

@app.route("/ui/wifi/hotspot/stop", methods=["POST"])
def ui_wifi_hotspot_stop():
    error = _wifi_refusal()
    if not error:
        try:
            wifi.stop_hotspot()
        except wifi.WifiError as exc:
            error = str(exc)
    # No forced scan: right after the access point goes down, NetworkManager is
    # busy rejoining a saved network and refuses one.
    return _hotspot_card(error=error)

@app.route("/manager")
def manager():
    return render_template("manager.html", page_title="Manager")

@app.route("/ui/manager/part-designer")
def ui_manager_part_designer():
    return render_template("partials/mgr_part_designer.html")

@app.route("/ui/manager/settings")
def ui_manager_settings():
    return render_template("partials/mgr_settings.html")

@app.route("/ui/manager/reports")
def ui_manager_reports():
    recipes = _recipes_enrich(_recipes_load())
    return render_template("partials/mgr_reports.html", recipes=recipes)

@app.route("/api/reports/summary")
def api_reports_summary():
    runs = job.history(limit=500)
    recipes = _recipes_enrich(_recipes_load())
    return jsonify({"runs": runs, "recipes": recipes})

@app.route("/api/reports/parts/<part_id>")
def api_reports_part(part_id):
    all_runs = job.history(limit=500)
    part_runs = [r for r in all_runs if r.get("part_id") == part_id]
    return jsonify({"part_id": part_id, "runs": part_runs})

@app.route("/api/reports/runs/<run_id>")
def api_reports_run(run_id):
    all_runs = job.history(limit=500)
    run_rec = next((r for r in all_runs if r.get("run_id") == run_id), None)
    events = job.events_for_run(run_id)
    return jsonify({"run_id": run_id, "run": run_rec, "events": events})

if __name__ == "__main__":
    # Werkzeug's dev server spawns an unbounded thread per request, so an unreachable
    # robot plus a few polling pages grows threads without limit on a 1-2GB Pi. waitress
    # caps them and reaps stuck clients. use_reloader stays off either way: a reloader
    # would give two processes, each with its own supervisor polling the robot.
    if os.getenv("WELDFLEX_DEV_SERVER") == "1":
        app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)
    else:
        from waitress import serve
        serve(app, host="0.0.0.0", port=PORT, threads=8, channel_timeout=30)
