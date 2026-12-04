"""The Admin page's Liberty Test: settings, the program build, the job kind and the routes.

No robot: the job manager runs against test_job_manager's FakeRobot, and the
route tests swap `job` for a recorder, as test_app_run_modes does.
"""

import importlib
import json
import re
import time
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
from test_job_manager import FakeRobot, make_manager, wait_for, wait_state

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

def _build(arm_mode="dry", cycles=3, cycle_counter=False):
    return build_liberty_test_lua(cycles, run_mode=RunMode(arm_mode, di_check=False),
                                  speed=15, settle_ms=400, after_fire_ms=900,
                                  cycle_counter=cycle_counter)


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
    # The cycle counts at the after-fire wait: past the shot, before the lift.
    assert "WaitMs(AFTER_FIRE_MS)" in lines[built.cycle_marker_line - 1]
    assert built.loop_start_line < built.cycle_marker_line < built.gate_line <= built.program_line_count
    body = "\n".join(lines[built.loop_start_line:built.cycle_marker_line])
    assert body.index("Lin(liberty_ground") < body.index("SetDO(DO_WELD, 1")
    tail = "\n".join(lines[built.cycle_marker_line - 1:built.gate_line])
    assert tail.index("WaitMs(AFTER_FIRE_MS)") < tail.index("Lin(liberty_air") < tail.index("WaitMs(BOUNDARY_MS)")


def test_program_moves_in_straight_lines_and_has_no_sub_file_or_pcall():
    text = _build().text
    assert "PTP(" not in text
    # No sub-file unless the counter is on, and then only the counter.
    assert "NewDofile" not in text
    counted = build_liberty_test_lua(3, run_mode=RunMode("dry", di_check=False), speed=15,
                                     settle_ms=400, after_fire_ms=900, cycle_counter=True).text
    assert re.findall(r'NewDofile\("([^"]+)"', counted) == ["/fruser/liberty_count.lua"]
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

    head_offset = (0.0, 0.0, 0.0)

    def jog_pose(self):
        self._maybe_fail("jog_pose")
        air = self.teach_point_pose("liberty_air")
        return [air[0] + self.head_offset[0], air[1] + self.head_offset[1],
                air[2] + self.head_offset[2]] + air[3:]

    def set_do_low(self, channel):
        self._maybe_fail(f"set_do_low:{channel}")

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
    # The counter sub-file first, as weld.lua goes before WeldFlex.lua.
    assert robot.uploaded == ["liberty_count.lua", LIBERTY_TEST_PROGRAM_NAME]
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


def test_liberty_run_refuses_unless_the_head_is_at_air(tmp_path):
    """The program's first move is a straight Lin to liberty_air from wherever
    the head is, so a start from anywhere else is refused."""
    robot = LibertyRobot()
    robot.head_offset = (0.0, 0.0, 40.0)
    mgr = make_manager(tmp_path, robot)
    _load(mgr)
    mgr.start()
    wait_state(mgr, JobState.ERROR.value)
    assert "Move to Air" in mgr.snapshot().error
    assert "run_program" not in robot.calls
    mgr.shutdown()


def test_stop_and_pause_release_the_trigger(tmp_path):
    robot = LibertyRobot()
    mgr = make_manager(tmp_path, robot)
    _load(mgr)
    mgr.start()
    wait_state(mgr, JobState.RUNNING.value)
    mgr.pause()
    assert "set_do_low:0" in robot.calls
    robot.calls.clear()
    mgr.stop()
    assert "set_do_low:0" in robot.calls
    mgr.shutdown()


def test_a_failed_trigger_release_does_not_block_the_stop(tmp_path):
    robot = LibertyRobot(fail={"set_do_low:0"})
    mgr = make_manager(tmp_path, robot)
    _load(mgr)
    mgr.start()
    wait_state(mgr, JobState.RUNNING.value)
    assert mgr.stop().state == JobState.STOPPED.value
    mgr.shutdown()


def test_part_runs_never_touch_the_trigger_on_stop(tmp_path):
    robot = LibertyRobot()
    mgr = make_manager(tmp_path, robot)
    mgr.load("p1", "Bracket", [{"x": 1, "y": 2}], cycles=1, arm_mode="dry", gate_mode="none")
    mgr.start()
    wait_state(mgr, JobState.RUNNING.value)
    mgr.stop()
    assert not any(c.startswith("set_do_low") for c in robot.calls)
    mgr.shutdown()


def test_program_drives_the_trigger_low_before_moving():
    text = _build().text
    assert text.index("SetDO(DO_WELD, 0, 0, 0)") < text.index("Lin(liberty_air")


def test_liberty_runs_record_no_weld_tuning_and_skip_today_totals(tmp_path):
    robot = LibertyRobot()
    mgr = make_manager(tmp_path, robot)
    _load(mgr)
    mgr.start()
    wait_state(mgr, JobState.RUNNING.value)
    mgr.stop()
    record = json.loads((tmp_path / "run_history.jsonl").read_text().splitlines()[-1])
    assert record["search_speed_mms"] is None and record["press_gain"] is None
    assert mgr.today_stats() == (0, 0)
    mgr.shutdown()


def test_move_to_air_accepts_a_point_below_the_bed():
    import point_moves
    zz = [0.0, 0.0, 0.0, 180.0, 0.0, 90.0]
    air = [300.0, 0.0, -100.0, 180.0, 0.0, 90.0]
    head = [0.0, 0.0, 50.0, 180.0, 0.0, 90.0]
    with pytest.raises(point_moves.PointMoveError):
        point_moves.plan_move("liberty_air", "to", head, zz, air)
    plan = point_moves.plan_move("liberty_air", "to", head, zz, air,
                                 min_z_rel=liberty_test.MIN_Z_REL_MM)
    assert plan.target[2] == -100.0


def test_points_check_skips_the_robot_while_a_job_runs(lib_app, monkeypatch):
    calls = []
    monkeypatch.setattr(lib_app.module.robot, "teach_point_pose", lambda n: calls.append(n))
    lib_app.job.snapshot = lambda: SimpleNamespace(active=True)
    response = lib_app.client.get("/ui/liberty/points")
    assert b"not checked" in response.data
    assert calls == []


# ---------------- cycle counting from the feed's line events ----------------

class FeedLibertyRobot(LibertyRobot):
    """The feed as it behaved live: the sampled line is 0 nearly all the time,
    and only the frame-by-frame line events show the program stepping."""

    def __init__(self):
        super().__init__()
        self.events: list[tuple[int, int]] = []

    def snapshot(self):
        with self._lock:
            return SimpleNamespace(**vars(self.snap), telemetry_source="8083")

    def feed_line_events_since(self, seq):
        with self._lock:
            latest = self.events[-1][0] if self.events else 0
            if seq is None:
                return latest, []
            return latest, [line for s, line in self.events if s > seq]

    def cycle(self, built):
        with self._lock:
            # As seen live: the descent and settle, then only the lift (the
            # marker and the boundary wait both go unreported this cycle).
            for line in (built.loop_start_line + 1, built.loop_start_line + 2,
                         built.cycle_marker_line + 1):
                self.events.append((len(self.events) + 1, line))


def test_liberty_counts_every_cycle_from_line_events(tmp_path):
    robot = FeedLibertyRobot()
    robot.feed(0)
    built = _build(cycles=3, cycle_counter=True)  # as the manager builds it
    mgr = make_manager(tmp_path, robot)
    _load(mgr)
    mgr.start()
    wait_state(mgr, JobState.RUNNING.value)
    for n in (1, 2, 3):
        robot.cycle(built)
        assert wait_for(lambda: mgr.snapshot().cycles_done == n), mgr.snapshot().cycles_done
    robot.feed(0, program_state=0)
    wait_state(mgr, JobState.COMPLETED.value)
    assert mgr.snapshot().error is None
    mgr.shutdown()


def test_liberty_ignores_line_events_from_before_the_run(tmp_path):
    robot = FeedLibertyRobot()
    robot.feed(0)
    robot.cycle(_build(cycles=3))  # a previous program's lines
    mgr = make_manager(tmp_path, robot)
    _load(mgr)
    mgr.start()
    wait_state(mgr, JobState.RUNNING.value)
    time.sleep(0.6)
    assert mgr.snapshot().cycles_done == 0
    mgr.shutdown()


# ---- the controller's own cycle count (system variable 11) ----

def test_cycle_counter_is_off_unless_the_host_turns_it_on():
    assert re.search(r"^CYCLE_COUNTER = 0$", _build().text, re.M)
    built = build_liberty_test_lua(3, run_mode=RunMode("dry", di_check=False), speed=15,
                                   settle_ms=400, after_fire_ms=900, cycle_counter=True)
    assert re.search(r"^CYCLE_COUNTER = 1$", built.text, re.M)
    # Written once per cycle, after the shot and before the counted wait, by
    # the sub-file: a system-variable write in the program itself is refused
    # at the upload check (live, 2026-12-04).
    lines = built.text.splitlines()
    body = "\n".join(lines[built.loop_start_line:built.cycle_marker_line])
    assert body.index("SetDO(DO_WELD, 1") < body.index('NewDofile("/fruser/liberty_count.lua"')
    assert "SetSysVar" not in built.text


def test_the_counter_sub_file_writes_only_when_called_and_stays_short():
    from lua_builder import LIBERTY_COUNT_PATH, liberty_count_line_count
    text = LIBERTY_COUNT_PATH.read_text(encoding="utf-8")
    code = [l for l in text.splitlines() if l.strip() and not l.strip().startswith("--")]
    # Every write sits behind the caller's switch.
    assert code[code.index("if LIBERTY_COUNT_RUN == 1 then") + 2].strip() == "if setter ~= nil then"
    # The upload check refuses a SetSysVarValue called by name (live,
    # 2026-12-04), so the setter is only ever looked up, as weld.lua does.
    assert not re.search(r"SetSysVar[Vv]alue\s*\(", text)
    assert "pcall" not in text
    # Its lines, reported while it runs, must sit below the loop start.
    assert liberty_count_line_count() < _build().loop_start_line


def _finished_record(tmp_path):
    rows = (tmp_path / "run_history.jsonl").read_text(encoding="utf-8").splitlines()
    return json.loads(rows[-1])


def test_controller_count_fills_cycles_the_line_tracker_missed(tmp_path):
    robot = FeedLibertyRobot()
    robot.feed(0)
    built = _build(cycles=3, cycle_counter=True)  # as the manager builds it
    mgr = make_manager(tmp_path, robot)
    _load(mgr)
    mgr.start()
    wait_state(mgr, JobState.RUNNING.value)
    robot.cycle(built)
    assert wait_for(lambda: mgr.snapshot().cycles_done == 1)
    # Two cycles the feed never showed, which the program counted itself.
    with robot._lock:
        robot.snap.stud_done_tag = 3
    assert wait_for(lambda: mgr.snapshot().cycles_done == 3), mgr.snapshot().cycles_done
    robot.feed(0, program_state=0)
    wait_state(mgr, JobState.COMPLETED.value)
    mgr.shutdown()
    record = _finished_record(tmp_path)
    assert record["status"] == "completed"
    assert record["controller_cycles"] == 3
    assert len(record["cycle_times"]) == 3


def test_a_short_end_rereads_the_controller_count(tmp_path):
    robot = FeedLibertyRobot()
    robot.feed(0)
    mgr = make_manager(tmp_path, robot)
    _load(mgr)
    mgr.start()
    wait_state(mgr, JobState.RUNNING.value)
    with robot._lock:
        robot.snap.stud_done_tag = 2
    assert wait_for(lambda: mgr.snapshot().cycles_done == 2)
    # The last cycle lands after the final sample: only the end read sees it.
    with robot._lock:
        robot.stud_tags = (3, 0)
    robot.feed(0, program_state=0)
    wait_state(mgr, JobState.COMPLETED.value)
    assert mgr.snapshot().error is None
    mgr.shutdown()


def test_without_the_counter_a_short_run_still_stops(tmp_path):
    robot = FeedLibertyRobot()
    robot.fail = {"reset_stud_progress"}
    robot.feed(0)
    mgr = make_manager(tmp_path, robot)
    _load(mgr)
    mgr.start()
    wait_state(mgr, JobState.RUNNING.value)
    # Left over from an earlier run: never read as this one's count.
    with robot._lock:
        robot.snap.stud_done_tag = 3
    time.sleep(0.6)
    assert mgr.snapshot().cycles_done == 0
    robot.feed(0, program_state=0)
    wait_state(mgr, JobState.STOPPED.value)
    assert mgr.snapshot().error == "Program ended after 0 of 3 cycles"
    mgr.shutdown()
    assert _finished_record(tmp_path)["controller_cycles"] is None


def test_uncounted_run_uploads_only_the_program(tmp_path):
    robot = LibertyRobot()
    robot.fail = {"reset_stud_progress"}
    mgr = make_manager(tmp_path, robot)
    _load(mgr)
    mgr.start()
    wait_state(mgr, JobState.RUNNING.value)
    assert robot.uploaded == [LIBERTY_TEST_PROGRAM_NAME]
    mgr.shutdown()


def test_a_refused_counter_file_runs_the_test_uncounted(tmp_path):
    robot = LibertyRobot()
    real_upload = robot.upload_program

    def upload(path, replace=False):
        if path.replace("\\", "/").endswith("/liberty_count.lua"):
            raise RuntimeError("controller refused liberty_count.lua")
        return real_upload(path, replace)

    robot.upload_program = upload
    mgr = make_manager(tmp_path, robot)
    _load(mgr)
    mgr.start()
    wait_state(mgr, JobState.RUNNING.value)
    assert robot.uploaded == [LIBERTY_TEST_PROGRAM_NAME]
    with robot._lock:
        robot.snap.stud_done_tag = 3
    time.sleep(0.6)
    assert mgr.snapshot().cycles_done == 0  # the uncounted program never writes 11
    mgr.shutdown()
