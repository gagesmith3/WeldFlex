"""The Admin page's Liberty Test: settings, the program build, the job kind and the routes.

No robot: the job manager runs against test_job_manager's FakeRobot, and the
route tests swap `job` for a recorder, as test_app_run_modes does.
"""

import importlib
import json
import re
from types import SimpleNamespace

import pytest

import liberty_test
from job_manager import JobError, JobState
from lua_builder import (
    LIBERTY_TEST_PROGRAM_NAME,
    WELD_PATH,
    WELD_PULSE_MS,
    RunMode,
    build_liberty_test_lua,
)
from robot_service import WeldFlexRobotService
from test_job_manager import FakeRobot, make_manager, wait_state

SETTINGS = {"speed": 10, "settle_ms": 500, "after_fire_ms": 1000}


# ---------------- settings ----------------

def test_settings_default_and_round_trip(tmp_path):
    path = tmp_path / "liberty_test.json"
    assert liberty_test.load(path) == liberty_test.LibertySettings()
    saved = liberty_test.LibertySettings(speed="20", settle_ms="250", after_fire_ms="0", cycles="100")
    liberty_test.save(saved, path)
    assert liberty_test.load(path) == saved
    assert saved.speed == 20 and saved.after_fire_ms == 0


@pytest.mark.parametrize("field,value", [
    ("speed", "0"), ("speed", "51"), ("speed", "10.5"), ("settle_ms", "-1"),
    ("after_fire_ms", "10001"), ("cycles", "0"), ("cycles", "1001"), ("cycles", "abc"),
])
def test_settings_refuse_out_of_range_values(field, value):
    with pytest.raises(ValueError):
        liberty_test.LibertySettings(**{field: value})


def test_a_bad_saved_value_falls_back_to_its_default(tmp_path):
    path = tmp_path / "liberty_test.json"
    path.write_text(json.dumps({"speed": 99, "settle_ms": 700}), encoding="utf-8")
    loaded = liberty_test.load(path)
    assert loaded.speed == liberty_test.SPEED_DEFAULT
    assert loaded.settle_ms == 700


# ---------------- program build ----------------

def _build(arm_mode="dry", cycles=3):
    return build_liberty_test_lua(cycles, run_mode=RunMode(arm_mode, di_check=False),
                                  speed=15, settle_ms=400, after_fire_ms=900)


def test_build_fills_every_marker():
    built = _build()
    assert "--{{" not in built.text
    assert built.program_name == LIBERTY_TEST_PROGRAM_NAME
    for row in ("speed = 15", "SETTLE_MS = 400", "AFTER_FIRE_MS = 900",
                f"PULSE_MS = {WELD_PULSE_MS}", "cycleCount = 3", "WELD_ARMED = 0"):
        assert re.search(rf"^\s*{re.escape(row)}$", built.text, re.M), row


@pytest.mark.parametrize("arm_mode,armed", [("live", 1), ("dry", 0)])
def test_run_mode_decides_whether_do0_fires(arm_mode, armed):
    text = _build(arm_mode).text
    assert f"WELD_ARMED = {armed}" in text
    # The pulse sits behind the WELD_ARMED check, never unconditionally.
    fire = text.index("SetDO(DO_WELD, 1, 0, 0)")
    assert text.rindex("if WELD_ARMED == 1 then", 0, fire) < fire


def test_marker_lines_bracket_the_cycle():
    built = _build()
    lines = built.text.splitlines()
    assert "for cycleIndex = 1, cycleCount do" in lines[built.loop_start_line - 1]
    assert "WaitMs(BOUNDARY_MS)" in lines[built.cycle_marker_line - 1]
    assert built.loop_start_line < built.cycle_marker_line < built.gate_line <= built.program_line_count
    body = "\n".join(lines[built.loop_start_line:built.cycle_marker_line])
    assert body.index("Lin(liberty_ground") < body.index("SetDO(DO_WELD, 1") < body.index("Lin(liberty_air")


def test_program_moves_in_straight_lines_and_has_no_sub_file_or_pcall():
    text = _build().text
    assert "PTP(" not in text
    assert "NewDofile" not in text
    assert "pcall" not in text


def test_pulse_matches_weld_lua():
    """Same cable and trigger as the normal process, so the same pulse."""
    weld = WELD_PATH.read_text(encoding="utf-8")
    pulse = re.search(r"^local WELD_PULSE_MS\s*=\s*(\d+)", weld, re.M)
    do_weld = re.search(r"^local DO_WELD\s*=\s*(\d+)", weld, re.M)
    assert int(pulse.group(1)) == WELD_PULSE_MS
    assert re.search(rf"^DO_WELD = {do_weld.group(1)}$", _build().text, re.M)


# ---------------- job kind ----------------

class LibertyRobot(FakeRobot):
    taught = {**FakeRobot.taught, "liberty_air": (100.0, 100.0), "liberty_ground": (100.0, 100.0)}
    tool_wobj = (2, 2)

    def active_tool_wobj(self):
        self._maybe_fail("active_tool_wobj")
        return self.tool_wobj

    def upload_program(self, path, replace=False):
        self._maybe_fail("upload_program")
        self.uploaded = getattr(self, "uploaded", []) + [path.replace("\\", "/").rsplit("/", 1)[-1]]
        return self.uploaded[-1]


def _load(mgr, **kw):
    args = dict(arm_mode="dry", di_check=False, kind="liberty_test", gate_mode="none",
                liberty=SETTINGS)
    args.update(kw)
    return mgr.load(liberty_test.PART_ID, liberty_test.PART_NAME, [], 3, **args)


def test_liberty_run_skips_the_ft_check_and_weld_lua(tmp_path):
    robot = LibertyRobot()
    mgr = make_manager(tmp_path, robot)
    _load(mgr)
    mgr.start()
    wait_state(mgr, JobState.RUNNING.value)
    assert "ft_config" not in robot.calls
    assert robot.uploaded == [LIBERTY_TEST_PROGRAM_NAME]
    mgr.shutdown()


def test_liberty_run_refuses_an_untaught_point(tmp_path):
    robot = LibertyRobot()
    robot.taught = {k: v for k, v in LibertyRobot.taught.items() if k != "liberty_ground"}
    mgr = make_manager(tmp_path, robot)
    _load(mgr)
    mgr.start()
    wait_state(mgr, JobState.ERROR.value)
    assert "liberty_ground" in mgr.snapshot().error
    assert "run_program" not in robot.calls
    mgr.shutdown()


def test_liberty_run_refuses_the_wrong_tool(tmp_path):
    robot = LibertyRobot()
    robot.tool_wobj = (1, 2)
    mgr = make_manager(tmp_path, robot)
    _load(mgr)
    mgr.start()
    wait_state(mgr, JobState.ERROR.value)
    assert "tool 1" in mgr.snapshot().error
    mgr.shutdown()


def test_liberty_load_needs_its_settings_and_no_gate(tmp_path):
    mgr = make_manager(tmp_path, LibertyRobot())
    with pytest.raises(JobError):
        _load(mgr, liberty=None)
    with pytest.raises(JobError):
        _load(mgr, gate_mode="pause")
    with pytest.raises(TypeError):
        mgr.load(liberty_test.PART_ID, liberty_test.PART_NAME, [], 3,
                 kind="liberty_test", gate_mode="none", liberty=SETTINGS)


def test_liberty_settings_are_recorded_with_the_run(tmp_path):
    robot = LibertyRobot()
    mgr = make_manager(tmp_path, robot)
    _load(mgr)
    mgr.start()
    wait_state(mgr, JobState.RUNNING.value)
    mgr.stop()
    mgr.shutdown()
    records = [json.loads(line) for line in (tmp_path / "run_history.jsonl").read_text().splitlines()]
    assert records[-1]["kind"] == "liberty_test"
    assert records[-1]["liberty"] == SETTINGS


# ---------------- routes ----------------

class RecordingJob:
    def __init__(self):
        self.loads = []
        self.starts = 0

    def load(self, *args, **kwargs):
        self.loads.append((args, kwargs))

    def start(self):
        self.starts += 1

    def snapshot(self):
        return SimpleNamespace(active=False)


@pytest.fixture
def lib_app(monkeypatch, tmp_path):
    monkeypatch.setattr(WeldFlexRobotService, "start", lambda self: None)
    module = importlib.import_module("app")
    monkeypatch.setattr(liberty_test, "SETTINGS_PATH", tmp_path / "liberty_test.json")
    job = RecordingJob()
    monkeypatch.setattr(module, "job", job)
    return SimpleNamespace(module=module, client=module.app.test_client(), job=job)


def test_page_renders_and_admin_links_it(lib_app):
    page = lib_app.client.get("/operator/liberty-test")
    assert page.status_code == 200
    assert b"Liberty Test" in page.data and b"/ui/liberty/start" in page.data
    assert b"/operator/liberty-test" in lib_app.client.get("/operator/admin").data


def test_start_refuses_without_live_or_dry(lib_app):
    for form in ({"cycles": "5"}, {"cycles": "5", "arm_mode": "armed"}):
        response = lib_app.client.post("/ui/liberty/start", data=form)
        assert b"Live or Dry" in response.data
    assert lib_app.job.loads == [] and lib_app.job.starts == 0


def test_start_refuses_a_bad_cycle_count(lib_app):
    response = lib_app.client.post("/ui/liberty/start", data={"cycles": "0", "arm_mode": "dry"})
    assert b"Cycles" in response.data
    assert lib_app.job.loads == []


def test_start_loads_a_liberty_job_with_saved_settings(lib_app):
    liberty_test.save(liberty_test.LibertySettings(speed=12, settle_ms=300, after_fire_ms=800))
    lib_app.client.post("/ui/liberty/start", data={"cycles": "100", "arm_mode": "live"})
    (args, kwargs), = lib_app.job.loads
    assert args == (liberty_test.PART_ID, liberty_test.PART_NAME, [], 100)
    assert kwargs["kind"] == "liberty_test"
    assert kwargs["arm_mode"] == "live"
    assert kwargs["di_check"] is False
    assert kwargs["gate_mode"] == "none"
    assert kwargs["liberty"] == {"speed": 12, "settle_ms": 300, "after_fire_ms": 800}
    assert lib_app.job.starts == 1


def test_save_route_validates_and_persists(lib_app):
    bad = lib_app.client.post("/ui/liberty/save", data={"speed": "90", "settle_ms": "1",
                                                        "after_fire_ms": "1", "cycles": "1"})
    assert "X-Liberty-Saved" not in bad.headers
    good = lib_app.client.post("/ui/liberty/save", data={"speed": "20", "settle_ms": "100",
                                                         "after_fire_ms": "200", "cycles": "50"})
    assert good.headers.get("X-Liberty-Saved") == "1"
    assert liberty_test.load().cycles == 50


def test_air_point_is_movable_through_the_points_routes(lib_app):
    assert liberty_test.AIR_POINT in lib_app.module._POINTS_BY_NAME
    # Not on the Points page grid.
    assert all(p["name"] != liberty_test.AIR_POINT for p in lib_app.module.POINTS)
