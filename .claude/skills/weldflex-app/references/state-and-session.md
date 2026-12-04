# State-dict pattern, recipe data model & run lifecycle

Verified against the code 2026-07-28. Earlier revisions of this file documented
`_run_session`, `_current_job`, `_lbt_session` and a poll-driven cycle loop —
**all of that is gone**, replaced by `backend/job_manager.py`. If you are reading
a cached copy that mentions `_lbt_session`, it is out of date.

## The pattern: module dict + lock + read-modify-render

Multi-step wizard/session state is carried across stateless HTTP requests as a
module-level `dict` guarded by a `threading.Lock`. Every mutating route does
its mutation inside a fresh `with <lock>:` block, then renders a partial from
a **snapshot** taken under the same lock. `_tcp_render()` is the
clean, factored example:

```python
def _tcp_render():
    with _tcp_lock:
        pts = set(_tcp_calib["points_recorded"])
        state = dict(_tcp_calib)
    return render_template("partials/tcp_calibrate_steps.html", points_recorded=pts, ...)
```

Every route that mutates `_tcp_calib` does its mutation inside its own
`with _tcp_lock:` block, then calls `_tcp_render()`. If you're adding a new
wizard, factor a render helper like `_tcp_render()` rather than repeating the
snapshot inline at every call site.

**When building the work-object calibration feature**, add a new
`_wobj_calib`/`_wobj_lock` pair and a `_wobj_render()` helper shaped exactly
like `_tcp_calib`/`_tcp_render()` — same points-recorded-as-set,
per-step-error-key structure. See the `fairino-sdk` skill's
`coordinate-calibration.md` for the SDK calls that go inside the mutating
routes.

## State inventory

| State | Lock | Shape | Notes |
|---|---|---|---|
| `_tcp_calib` | `_tcp_lock` | `points_recorded` (a `set`), `drag_point`, `drag_error`, `record_error`, `apply_error`, `applied`, `tcp_offset` | The only module-level session dict left. Working reference for the wizard pattern. |
| recipes.json | `_rec_lock` | see below | File-backed, not a dict. Every read-modify-write goes under this lock. |
| the current job | *(inside `JobManager`)* | `JobSnapshot` | **Not** module state in `app.py`. `job = JobManager(...)` owns it behind its own internal lock. |

**No run state lives in `app.py`.** Don't add any. `/ui/job/*` routes are thin
adapters that call a `JobManager` method and re-render from the returned
snapshot.

## Recipe data model

Storage: `backend/recipes.json`, a flat JSON array, loaded/saved via
`_recipes_load()` / `_recipes_save()` under `_rec_lock`.

```json
{
  "id": "uuid4-string",
  "name": "demo",
  "studs": [{"x": 100, "y": 300}, ...],
  "created_at": "ISO-8601 UTC",
  "updated_at": "ISO-8601 UTC",
  "times_ran": 0,
  "avg_cycle_time": null,
  "last_run": null,
  "pause_points": []
}
```

`times_ran` / `avg_cycle_time` / `last_run` **are now live** — `_on_job_finish()`
folds each finished run into the part's lifetime stats, wired in
as `JobManager(robot, on_finish=_on_job_finish, ...)`. `times_ran` counts
*cycles*, not jobs, and `avg_cycle_time` is a running mean over every cycle the
part has ever produced.

**`pause_points` is still dead.** Written as `[]` at creation — two separate
write sites in `app.py`, both just `"pause_points": []` — and read by nothing;
`lua_builder._stud_rows` consumes only `x` and `y`. Per-stud operator waits do
not exist yet; see `docs/ARCHITECTURE.md`. Do not build anything that assumes
this field means something.

**Optional fields keep their saved value when a form omits them.** Not every
save form posts every field (the operator Parts editor and the Single Shot form
post fewer than the part designer), so a field that is missing from the form
leaves the saved value alone instead of resetting it. That keep-if-missing rule
is what the fields below follow.

**`di_check` is always `true` on a customer part** (since `9e5677e`).
`_recipes_load()` migrates every non-`system` recipe to it and
`/ui/recipes/save` ignores the field for them; only the Single Shot record
honours a posted `di_check`, under the keep-if-missing rule. `RunMode` and
`WELD_DI_CHECK` still carry both values for that record. The removed per-part
switch is archived at the `archive/di-check-ui` tag.

**`voltage`** is whole volts, 1 to `VOLTAGE_MAX_V` (200), or `null` when not
set. It is saved and shown back (Part Settings → Weld, the operator's part
details) and read by nothing else yet. On save it follows the keep-if-missing
rule; blank posts `null`, and anything else out of range is refused.

**`origin_corner` says which bed corner the studs are measured from**:
`front_left` (the taught `zerozero`), `front_right`, `back_left` or
`back_right`, with X/Y running inward from it. A record without it reads as
`front_left` in `_recipes_enrich()`, so no migration writes it. On save it
follows the keep-if-missing rule, because only the part designer sends
it and the operator Parts editor's save must not re-corner a part. An unknown
value is refused, not defaulted. **Stored studs are therefore not robot
offsets.** Anything that moves to a stud must resolve it through
`part_origin.resolve_studs()`/`resolve_point()` first, as `lua_builder`,
`JobManager.load` and `/ui/parts/goto` do. A corner other than front-left is
measured from its taught controller point (`part_origin.CORNER_POINTS`):
`JobManager.load` reads it once, keeps the `CornerRef` on the session, and the
build uses that same ref. The Single Shot record ignores the
field; its target is always measured from `zerozero`.

**A part has three heights, all in mm above `part_z`** (since 2026-10-01):
`safe_z` is the plane the legs to and from `homewf` travel at, `retract_z` the
plane `weld.lua` lifts to after each stud (since 2026-10-02, published as
`Z_RETRACT`; the next stud feeds there) and the head travels at between studs,
and `search_z` where each search starts. **`retract_z` changed meaning that day.** From 2026-09-22 until
then it held the Search Height and a run travelled between studs at Safe Z;
`_recipes_load()` moves it to `search_z` and starts `retract_z` at `safe_z`, so
a migrated part travels as it did until someone lowers it. Run records follow
the same split, and `mgr_reports.html`'s `heights()` reads all three formats.
Heights out of the order `search_z` ≤ `retract_z` ≤ `safe_z` are refused on
save, at `JobManager.load` and in `build_weldflex_lua`
(`lua_builder.check_travel_heights`; the Safe Z half since 2026-10-02). On save both follow
the keep-if-missing rule, except that a form posting `retract_z` with
no `search_z` is a page loaded before the change, and its `retract_z` is read
as the Search Height. The Single Shot record uses only `safe_z`, labelled
"Shot Height" on its page: a shot searches from it, retracts back to it and
feeds there.

`_recipes_load()` auto-migrates any recipe missing an `id` by assigning a fresh
UUID and re-saving. `_recipes_enrich()` derives `studs_count` and
a human `updated_label` for display. `_parse_studs()` /
`_preview_data()` support a freeform textarea → SVG preview as an
alternative input mode to the coordinate-table UI.

## Run lifecycle

Owned entirely by `backend/job_manager.py`. `app.py` never advances a job.

```
POST /ui/job/load     → queued      (JobManager.load: validates gate_mode and start_stud, stores studs+cycles)
POST /ui/job/start    → starting    (returns immediately; build→upload→run on a job-launch thread)
                      → running     (once ProgramRun returns and the tracker is armed)
                      → error       (any launch exception)
POST /ui/job/pause    → paused      (from running)
POST /ui/job/resume   → running     (from paused)
POST /ui/job/continue → running     (from gated — operator finished the part swap)
POST /ui/job/stop     → stopped     (from any active state)
POST /ui/job/clear    → idle        (dismiss a terminal result; refused while active)
GET  /ui/job/status   → read-only re-render. Advances nothing.
```

With **no active job**, pause, resume and stop still work: they act on
whatever program the controller is running (one started from the pendant or web
app, or one a lost run left going), through `JobManager._program_command`, and
refuse unless the controller's own program state allows it.

Plus the states the **monitor thread** drives on its own: `gated` (cycle
boundary reached in `pause` gate mode), `completed`, `stopped`, `error`, and
`interrupted` (the link has read faulted for `LINK_LOST_GRACE_S`, timed by the
session itself). The job also **follows the controller**, like the vendor web
app: a pause or resume made at the pendant or web app moves it to `paused` or
`running` once the controller has reported it steadily for `EXTERNAL_ADOPT_S`
(`_adopt_external_locked`), and a held job whose program steadily reads
`stopped` finishes as `stopped`. For `COMMAND_SETTLE_S` after our own
Pause/Resume/Continue, a contradicting cached state is treated as stale rather
than adopted.

**`clear` is also the mode handoff.** `run_program` puts the controller into
auto (`Mode(0)`) and nothing takes it out when the program ends, so
`JobManager.clear()` calls `robot.set_manual_mode()` (`Mode(1)` — the green
indicator) after dropping the session. It runs outside `_lock`, and a failure
never undoes the clear: the manager returns an otherwise-idle snapshot carrying
`error="Job cleared, but the robot stayed in auto mode: …"`, which
`partials/current_job.html` renders through its normal `job.error` slot. Like
any note in that panel, it survives only until the next `/ui/job/status` poll
(~3 s) — the durable record is the `clear` event and a `log.warning`.

**Architectural note — the inverse of the old design.** Cycle advancement is
*not* poll-driven. `JobManager._monitor_loop` runs at 250 ms on its own daemon
thread and reads only the link's cached snapshot, so **a job keeps advancing
with the kiosk tab closed**. `GET /ui/job/status` is a pure read. The old
`/ui/operator/current-job` handler that advanced cycles as a side effect of
being polled is gone; don't reintroduce that shape.

Two concurrency rules the manager depends on, which you must preserve if you
touch it:

1. **No robot I/O and no file I/O under `_lock`.** An SDK call can block for
   seconds and the lock is on the path of every status poll. The monitor
   computes transitions under the lock and returns *deferred actions* the caller
   runs after releasing it.
2. **Every mutation is `run_id`-checked.** A stale thread from a finished job
   must not be able to touch the next job's session.

## Cycle counting

The generated program's line numbers are the signal. `lua_builder` returns
`loop_start_line` and `cycle_marker_line` for the text it just produced, and
`CycleTracker` banks a cycle on **one** signal:

- **boundary dwell** — a sample at or past `cycle_marker_line`. The marker is a
  `WaitMs(BOUNDARY_MS)` long enough that a 250 ms poll cannot step over it.

The one exception is the `pause`-mode gate, which banks a cycle whose dwell no
sample landed in (see the gate section below).

A later sample *below* the marker but at or above `loop_start_line` re-arms the
counter for the next cycle. That re-arm is level-triggered, not edge-triggered,
because the wrap itself normally happens while the job is `gated` and nothing is
sampling at all.

Two things this must not go back to doing — both were real bugs, fixed 2026-07-28:

- **Do not key the re-arm on seeing `loop_start_line`.** That's the `for
  cycleIndex` statement, the lowest-numbered line in the loop, executing in
  microseconds against a 250 ms sampler. It is never sampled. Keying on it
  latched the counter after cycle 1, so `cycles_done` stuck at 1 and the
  inter-cycle gate never fired again — the robot ran the rest of its cycles with
  nobody swapping parts.
- **Do not treat "the reported line went backwards" as a cycle.** The inner stud
  loop walks the body once per stud, so body lines are non-monotonic *within* one
  cycle. A backwards jump cannot distinguish an inner iteration from an outer one.

The cost is that missing every sample across the whole dwell stalls the count.
That's why `BOUNDARY_MS` is 1500 ms, and 3000 ms in `pause` gate mode (see the
gate section below for what that longer dwell buys now). A zero-stud part has no
executable line below the marker and so cannot re-arm — a config error the
builder already flags.

Repeated identical samples are ignored via the link's `line_edge_seq`, which only
advances when the reported line changes.

**`NewDofile` line aliasing — fixed 2026-08-06.** `GetCurrentLine` reports the
*sub-file's* line numbers while a `NewDofile`'d chunk executes (live
2026-07-28 — line 262 was weld.lua's `searchForStud` with the weld-test
harness loaded), with nothing distinguishing which file a number belongs to.
This was flagged here as a blocker for the weld.lua hookup but **shipped
unfixed** on 2026-08-03 — `WeldFlex.lua`'s and `weld_faceplate.lua`'s
`cycle_marker_line` (~88/~90) sat well inside weld.lua's own ~500-line range,
so the very first sample taken while a stud's `weld.lua` call was running
looked like "past the boundary" and banked a cycle seconds into the weld,
well before the real dwell. `cycles_done` raced past `cycles_target` before
the gate check (`done < target`) could ever fire, so `pause` mode silently
never gated — the robot just ran straight through, indistinguishable from a
normal completed cycle. First caught live on `weld_faceplate.lua` 2026-08-06.

Fixed with a ceiling, not a file-identity check (`GetCurrentLine` still
doesn't report one): `BuiltProgram.program_line_count` is the caller
program's own text length, and `CycleTracker(..., program_max_line=...)`
ignores any sample past it — only a `NewDofile`'d sub-file can report a line
number beyond the end of the caller's own file. `job_manager._launch()` wires
`built.program_line_count` through for every `kind`. Residual risk is
negligible and of the same shape already accepted for `loop_start_line`:
weld.lua's own top-of-file constant declarations (not its function bodies,
which sit at much higher line numbers) briefly occupy the same low-number
range as the caller and execute in microseconds, so a 250 ms sampler
essentially never lands there. See `CycleTracker`'s docstring
(`backend/job_manager.py`) and `tests/test_cycle_tracker.py`'s "NewDofile line
aliasing" section.

**The ceiling left a gap, closed 2026-10-05.** A weld.lua line *between* the
marker and the caller's length still read as the boundary dwell. Long parts
put the marker there: a 41-stud program's marker sat at line 180, and on
2026-09-30 a live fabtech polygon run was marked completed 8 s in while the
robot kept welding, so the fault that followed never reached the run log. Both
builders now call `lua_builder._pad_past_sub_file()` before the marker line,
which inserts blank lines until the marker is numbered past weld.lua's uploaded
line count plus a margin. Every weld.lua line is now below the marker and can
only re-arm the tracker. `tests/test_lua_builder.py` pins the marker past
weld.lua for 0-300 studs, and `tests/test_job_manager.py` feeds every weld.lua
line to a 41-stud tracker.

## The inter-cycle gate (`gate_mode="pause"`)

**The program holds itself. The host does not stop it.** `lua_builder._gate_rows`
emits the controller's own `Pause()` instruction (FR Lua manual §3.1.3) at the
gate line, wrapped in `if cycleIndex < cycleCount then` so the last cycle does
*not* hold — nothing would release it, and the run still has its home return to
do after the loop. `job_manager._paused_at_gate_locked` then decides whether a
`paused` reading is that gate and moves the job to `gated`; `/ui/job/continue` →
`ProgramResume` releases it. Not every `paused` is the gate: it must not be the
operator's own Pause still in flight, the stale `paused` the cache holds for a
heartbeat after Resume/Continue, or a pause mid-body (the line must be at or past
the marker, or the gate already armed). Each of those once banked a phantom
cycle and put up the part-swap prompt. If the dwell went unsampled, the gate
banks the cycle itself (`CycleTracker.bank_if_uncounted`); otherwise it doesn't,
or every gated cycle would count twice.

**Do not go back to gating by host-issued `ProgramPause`.** That was the original
design and it failed on hardware 2026-08-06: the manager could only *send* the
pause after it saw the cycle marker, and it had to make the round trip before the
dwell ran out. On the faceplate run it never landed — the robot welded, retracted,
opened DO1 and drove straight back down into the next cycle. (The same run also
hit the `NewDofile` aliasing bug below; fixing that alone would still have left the
gate depending on host timing to stop a moving welder.)

A `ProgramPause` is still sent, but only as a **backstop**, and only after the
whole boundary dwell plus `GATE_PAUSE_GRACE_S` has passed with no paused report —
that is what `pause` mode's longer `BOUNDARY_MS` buys now. The cycle banks at the
*start* of the dwell and `Pause()` runs at the end of it, so the gate is armed
(`gate_pending`) well before it can possibly be held. The `gated` event records
`held_by` — `"program"` or `"host"` — so the audit trail says which one actually
stopped the robot. Both paths fail closed: a gate that cannot hold ends the run
rather than letting it weld on with nobody swapping parts.

Two things to know before touching it:

- The resolution lives in `_tick_locked`, not in a wait loop. `_gate` used to
  block the monitor thread; it must not — the 250 ms tick is also what watches
  for faults and lost links.
- No program holds an output through the gate any more. The old faceplate
  program's DO1 hold went away with it (2026-09-14). Whether a paused program
  keeps its outputs is still a persistent controller setting
  (`SetOutputResetCtlBoxDO`) WeldFlex does not touch — see the `fairino-sdk`
  skill's `controller-lua-api.md`.

Testing: `tests/test_cycle_tracker.py` drives the detector directly, and
`tools/stub_robot.py --cycle LOOP_START:MARKER:CYCLES` scripts a `GetCurrentLine`
feed without a robot. Both deliberately omit the loop head from their sequences —
if you make either one emit it, you are testing a controller that doesn't exist.

## Persistence

| File | Written by | Shape |
|---|---|---|
| `backend/run_history.jsonl` | `JobManager._finish` | one record per finished run |
| `backend/run_events.jsonl` | `JobManager._event` | load/start/cycle/gated/stop/… audit trail, rotated at 512 KB |

JSONL, not a JSON array: append is O(1), there's no read-modify-write of the
whole file, and a power cut mid-write costs one line instead of the lot. A
malformed line is skipped on read, not fatal.
