# WeldFlex — what it is and what it does

WeldFlex is the **host-side orchestration layer** for a FAIRINO FR-16 cobot doing
stud welding. It does not do motion control — Fairino's controller does that, and
WeldFlex talks to it over the vendor Python SDK.

WeldFlex's job is to own everything *around* the motion:

- hold the part definitions (where the studs are),
- generate the Lua program from a part,
- push that program to the controller and run it,
- own the run — state, progress, controls, history — so an operator on a kiosk
  touchscreen can run a job without touching the teach pendant.

The operator-facing intent is captured in [`orderofevent.md`](../orderofevent.md)
at the repo root; that file is the spec, this one maps it onto the code.

> **A live run welds for real.** As of the 2026-08-03 rewrite (commits
> `11aff8c`/`e55a18b`) the generated program calls `programs/weld.lua` per
> stud, which fires the arc once its two DI checks pass (a part always checks;
> only a Single Shot can turn them off). Live or Dry is picked for every run. A dry run
> follows the same search, press, hold, retract, and feeder sequence, but sets
> `WELD_ARMED = 0` so it never pulses the weld trigger output.

## The four layers

| Layer | Owns | Code |
|---|---|---|
| **Part Library** | Named parts, each an x/y stud list measured from one bed corner | `backend/recipes.json`, `/operator/parts` |
| **Job Manager** | The current run: state, cycle count, controls, history | `backend/job_manager.py` |
| **WeldFlex.lua** | The welding process on the controller | `programs/WeldFlex.lua` + `backend/lua_builder.py` |
| **Robot Software** | Motion, IO, safety — Fairino's, not ours | `backend/robot_link.py` → `backend/robot_service.py` → vendor SDK |

Strictly one-way: `app.py` → `job_manager.py` → `robot_service.py` →
`robot_link.py` → SDK. The job manager never touches `robot_link` or the SDK
directly, and no run state lives in `app.py`.

## Normal operation, mapped to code

1. **Operator selects a part** — `/operator/parts` renders the library from
   `recipes.json`.
2. **Prompted for cycle count, starting stud and Live or Dry** — the
   `#run-modal` block in [`parts.html`](../backend/templates/parts.html).
   Neither mode is preselected; Run stays disabled until one is tapped.
   Starting stud opens on the stud after the one the part's last live run
   stopped on (the recipe's `stud_progress`), else 1; it is changed to resume
   a part partway (see below).
3. **Job is loaded into the Job Manager** — `POST /ui/job/load` in
   [`app.py`](../backend/app.py) calls `JobManager.load()`, which queues the
   part and redirects the browser to `/operator`.
4. **Operator hits Run** — `POST /ui/job/start`. `JobManager.start()` returns
   immediately in `starting` and does the slow work (build → upload → run) on its
   own thread, so the POST never blocks the kiosk for the length of a program load.
5. **Job runs the requested cycles** — a monitor thread polls the link's cached
   snapshot every 250 ms and banks a cycle when `GetCurrentLine` crosses the
   generated program's loop/marker lines.
6. **Job completes** — a terminal state is recorded once, and the run is appended
   to `run_history.jsonl`. A part run's record also says the last stud it
   reached and where the next run picks up, read from the controller after the
   program ends (see "A run records the last stud it reached" below).

Because progress is driven by the manager's own thread rather than browser
polling, **a job keeps advancing with the kiosk tab closed** — that is the
"persists no matter what page the user is on" requirement, and it is met.

Step 5 used to be the fragile one and no longer is. Cycle counting read
`GetCurrentLine` over XML-RPC, and the controller stops answering XML-RPC for
the whole of a force operation — so a cycle boundary falling inside that window
could be missed. Since `f41dd0a` the monitor reads the consolidated
`get_universal_state()`, which takes the line from the pushed port-8083 feed
that rides through the outage. What remains is that a cycle boundary is still a
*line number* the host has to recognise rather than a count the program
publishes outright. `docs/ROBOT_TELEMETRY.md` is the authoritative spec for all
of this.

## How a part becomes a program

The studs are **inlined at build time**, not read at runtime. `lua_builder.py`
substitutes named `--{{MARKER}}` lines in the `programs/WeldFlex.lua` template and
re-uploads the whole file on every run, replacing `/fruser/WeldFlex.lua` on the
controller.

This is deliberate. The same pass that emits the text returns the **line numbers**
of the loop head and the cycle-boundary dwell in the *generated* file, and those
line numbers are what the cycle detector counts against. Searching for them
afterwards would be fragile; deriving them from the build is not.

Consequences worth knowing:

- Never edit the copy on the controller. Edit `programs/WeldFlex.lua`, which is
  the only place motion parameters (`tool`, `wobj`, `speed`, `Z_CLEARANCE`) live.
- Recipe values such as speed and clearance are emitted through markers. When a
  part enables Dynamic Speed Compensation, the builder additionally emits a
  speed and possible dwell for each non-first stud-to-stud move. DSC never
  changes home, first-stud approach, descent, or return-home speed, and it stays
  unavailable until a machine-specific dry-run timing calibration is accepted.
  The pendant's Auto Speed is a global multiplier/cap over those percentages;
  set it to 100% before calibrating or running DSC, or even a generated 100%
  leg will be limited below its intended speed.
- **The search speed and press gain are machine settings, not recipe values**
  (`9b7d357`; the press gain replaced a press speed in `7b60f12`/`40f0401`).
  Admin's Weld Tuning panel saves them to `backend/weld_tuning.json`
  (gitignored) through `/ui/weld-tuning/save`. `JobManager._launch` reads them
  when Run is pressed, so a change made after a job is loaded still applies.
  `--{{SEARCH_SPEED}}` and `--{{PRESS_GAIN}}` publish them in both templates,
  and each run's history records them. Out of range is refused at save, and
  the builders only take a validated `WeldTuning`.
- **The run mode is emitted the same way, through one marker.** A run's mode is
  two switches, resolved once by `lua_builder.RunMode`: `arm_mode` (Live or
  Dry, chosen for every run, with no default at any layer) and `di_check`
  (saved on the recipe). `--{{RUN_MODE}}` expands to `WELD_ARMED`
  and `WELD_DI_CHECK` above the cycle loop, and neither caller template derives
  or changes them. DI check off skips the DI0 welder-ready wait and both DI1
  stud-on-work checks, **live runs included**. That was the owner's decision on
  2026-09-14, which also removed the `atlas`/`liberty` welder profile, its
  dry-only guards, and the configurable trigger output (now fixed in `weld.lua`
  at DO0 for 250 ms). Since `9e5677e` a customer part's `di_check` is always
  true: `_recipes_load()` migrates every non-system recipe to it and
  `/ui/recipes/save` ignores the field for them, because the per-part switch
  existed only to run the Liberty welder. The Single Shot record keeps its
  toggle, so `RunMode` and `WELD_DI_CHECK` still carry both values; the removed
  switch is archived at the `archive/di-check-ui` tag.
- **A run can start partway through the stud list** (2026-09-30). A fault
  cancels the program and nothing resumes it, so finishing the part used to
  mean deleting the studs already welded from the recipe. The run modal's
  Starting Stud is the stud to start at, counted from 1 in the part's own stud
  order: the next one after the last stud welded. `lua_builder.parse_start_stud`
  takes 1, the field's default, as the whole part, reads 0 and blank the same
  way, and refuses anything that isn't a stud on the part rather than clamping
  it.
  `--{{START_STUD}}` publishes it and `WeldFlex.lua` starts **the first cycle
  only** there; every later cycle welds the whole list, since those are new
  parts. The job panel and the run history carry a "from stud N" tag. It is a
  per-run value like the cycle count; what the recipe keeps is only where its
  last live run stopped (next bullet), which the modal offers as the default.
  Single Shot does not take one.
- **A run records the last stud it reached** (2026-10-05). `WeldFlex.lua`
  writes system variable 11 after each stud's `weld.lua` sequence finishes,
  and `weld.lua` writes 12 just before the arc, both as `cycle * 1000 + stud`.
  The job manager zeroes them before the run, samples them while it runs (the
  job panel's "stud N/M") and reads them again once it ends, since system
  variables outlive the program. A stud whose arc fired counts as welded even
  if the run stopped before its retract. Each part run's history record gets
  `last_stud`, `last_stud_cycle`, `last_stud_partial`, `next_stud` and
  `stud_progress_exact` (false when the controller couldn't be read at the end
  and the last sample stood in). A **live** run also writes the recipe's
  `stud_progress`, which the Load modal opens on and Reports shows as "Next
  stud"; a dry run never moves it, and saving the part with different studs
  drops it. This is what the trade-show flow uses: stop a part early to save
  plate, and the next Load picks up after the last stud.
- **Single Shot uses the same machinery.** `JobManager.load(kind="single_shot")`
  builds `programs/single_shot.lua` with `build_single_shot_lua`: one cycle,
  one target from the `"system": "single_shot"` record in `recipes.json`, no
  home moves, and the same `RUN_MODE` marker. `weld.lua` feeds after the shot.
- **So does the Liberty Test** (Admin → Liberty Test, 2026-12). The Liberty
  battery welder gun rides on the robot on the normal trigger cable (DO0).
  `JobManager.load(kind="liberty_test")` builds `programs/liberty_test.lua` with
  `build_liberty_test_lua`: N cycles of `Lin` from the taught `liberty_air` down
  to `liberty_ground`, settle, a 250 ms DO0 pulse (live only), wait, `Lin` back
  up. No `weld.lua`, no F/T check, no DI check (the gun sends nothing back).
  A start is refused unless tool 2 / wobj 2 are active, both points read back,
  and the head is within 5 mm / 2° of `liberty_air` (the page's Move to Air,
  the Points safe move, puts it there). The program drives DO0 low first, and
  the job manager drives it low again after a Liberty run stops or pauses,
  since a program halted mid-pulse leaves it high. Settings (speed, settle,
  after-fire wait, default cycles) are in `backend/liberty_test.json`, not
  `recipes.json`. Liberty runs are left out of the day's totals.
  The program writes its own cycle count to system variable 11 after each
  shot (once the host has zeroed and read it back), and the run's count is
  the larger of that and the line tracker's: the tracker alone missed 3 of
  100 live on 2026-12-04. A program that ends short is re-read once before
  the run is called stopped. When a run ends, `slack_notify` posts the result
  through connectBot's notification bridge if `WELDFLEX_SLACK_BRIDGE_URL` and
  `_TOKEN` are set.
- **A stud is stored the way the part is measured, and inlined the way the
  robot needs it.** Each part saves an `origin_corner`, the bed corner it is
  tooled against, and its X/Y run inward from that corner so they are never
  negative. Before inlining, `lua_builder` resolves them through
  `backend/part_origin.py` into offsets from the one taught point, `zerozero`,
  at the bed's front-left. Each other corner is its own taught point
  (`zerozero_fr`, `zerozero_bl`, `zerozero_br`), read from the controller at job
  load and at Goto; a stud is that point's X/Y offset from `zerozero` plus its
  own X/Y, with X mirrored for a right corner and Y for a back one. A corner
  point that isn't taught, sits on the wrong side of `zerozero`, or is more than
  25 mm off `zerozero`'s bed edge is refused. The corner point's Z is not used.
  Front-left studs are inlined unchanged and read no point. This replaced
  stop-to-stop spans in .env (`WELDFLEX_BED_X_MM`/`_Y_MM`), which were never
  measured and put the first front-right Goto ~3 in off (2026-09-25). Mirroring the studs is safe
  where mirroring a frame would not be: a user frame has to stay right-handed
  with +Z up, but a stud is a point welded with the tool vertical, and DSC only
  uses the distances between studs. `JobManager.load` resolves the studs too,
  so a stud that would flip across the bed is refused at load, not at Run.
- **Studs near the robot base are refused, if the base is configured.** Near
  J1 the arm can't hold the head vertical without folding J2 up under it, and
  the controller has no model of the weld head to catch that.
  `backend/base_keepout.py` checks each resolved stud, and each level move
  between consecutive studs, against a circle around J1, both in
  `build_weldflex_lua` and at `JobManager.load` for parts. Host moves (Goto and
  the Points page) check their target and level leg the same way. It is off unless
  `WELDFLEX_BASE_X_MM`, `_Y_MM` and `_KEEPOUT_MM` are all set, because a guessed
  base position would refuse good studs or pass bad ones, and `.env.example`
  ships them commented out. The legs to and from `homewf` and Single Shot's
  target are not checked.
- `WeldFlex.lua` applies each stud position through
  `PointsOffsetEnable(0, ...)`, so percentage-mode `Lin` calls must use
  `Lin(point, speed, -1, 0, 0)`. Its final `0` means no *inline* offset; it is
  not a speed setting. Do not set it to `1` unless the full inline offset
  argument list follows.
- `tool` and `wobj` are **coordinate-frame slot ids**, not speeds — `tool` is the
  `SetToolCoord` id (1–15) the TCP calibration writes to, `wobj` the
  `SetWObjCoord` id. `speed` is the requested motion percentage passed to the
  generated `Lin` moves. They look interchangeable in the file header and are
  not; renaming one to the other would silently drop the calibrated frame.
- The checked-in template is valid standalone Lua — a zero-stud, one-cycle no-op —
  so it can be syntax-checked on its own.
- Moving a marker line is safe. Deleting one raises at build time.

## Job states

`idle → queued → starting → running → completed`, plus `paused` (operator),
`gated` (holding at a cycle boundary for a part swap), and the terminal failures
`stopped`, `error`, `interrupted` (the link died mid-run). The job follows the
controller: a pause, resume or stop made at the pendant or in the vendor web app
is adopted once the controller reports it steadily, rather than ignored.

`gated` comes from `gate_mode`, which controls what happens *between* cycles:

| Mode | Behaviour | Status |
|---|---|---|
| `none` | Runs straight through | Works |
| `pause` | The **program pauses itself** — `lua_builder._gate_rows` emits a `Pause(PAUSE_GATE_CODE)` at the gate line, skipped after the last cycle. The host only watches for the paused state and offers Continue | **Default.** A host-issued `ProgramPause` is now only the backstop `job_manager._gate` sends if the program has not held by the end of the dwell — gating *by* `ProgramPause` did not reliably stop the robot on hardware |
| `di` | Lua blocks on `WaitDI` for a part-ready input | Built, **not commissioned** — the DI number is unknown, and the job manager has no `di` handling: the job reads `running` while the program waits on the input. The DI level itself is readable now, from the port-8083 feed |

## Not yet implemented

These are known and intentional, not oversights. Do not write code or docs that
assume they work.

| # | Gap | Detail | Owner |
|---|---|---|---|
| 1 | **Arming is chosen at load, not confirmed at Run** | The run modal and the Single Shot confirm require a tap on Live or Dry for every run, and the job panel shows LIVE/DRY and DI OFF for the whole job. Pressing Run on the operator page still starts a loaded live job with no further confirmation. Dry sets `WELD_ARMED = 0` and runs the same motion/process sequence without pulsing the weld trigger output. | Unassigned |
| 2 | **User-entered waits are a dead field** | Every recipe carries a `pause_points: []` — written in two places in [`app.py`](../backend/app.py), read nowhere — not `lua_builder.py`, not the part designer. `lua_builder._stud_rows` consumes only `x` and `y`. The per-cycle `gate_mode` is a *different* feature and does not cover this. | Deferred — wait system to be refactored later |
| 3 | **The telemetry cutover is essentially done** | Program state, current line, fault codes, force, cycle counting **and now the DI and TCP-pose displays** come from the port-8083 push; CNDE survives only as a force fallback, so a dead CNDE port no longer means dead force. The heartbeat is down to one round trip while a frame is fresh. What is left is structural, not a migration: Lua system variables (the phase code and press diagnostics) have no feed equivalent and stay on XML-RPC permanently. | Gage — see `docs/ROBOT_TELEMETRY.md` |
| 4 | **No boot splash on the HMI** | From power-on the panel is black for ~6 s, then shows sideways console text until the kiosk starts at ~15 s. The options were researched on 2026-10-05 and nothing is built. The recommendation is a Plymouth splash with the WeldFlex logo, held on screen until cage takes over. Raspberry Pi's own full-screen splash can't run on the held EDATEC kernel. Measurements, options and open decisions: [`rpi-kiosk-deploy.md` → Boot splash](../.claude/skills/deployment-targets/references/rpi-kiosk-deploy.md#boot-splash-not-implemented). | Parked 2026-10-05 — owner to revisit |

Gap 2 is the one most likely to mislead: the data model looks like it supports
per-stud waits and it does not.

**Return-to-home is now built** (was gap 2 here as of 2026-07-28): a home
approach runs before the cycle loop starts and a home return runs at the end of
every cycle, both gated by `WeldFlex.lua`'s `USE_HOME_MOVE` flag. Do not
describe this as missing.

**A run never moves Z and X/Y together** (owner, 2026-09-22). Every move is
straight up, straight down, or level. A part has three heights, all measured up
from `zerozero` in the workpiece frame and stacked on Part Z:

1. `homewf`, which is taught at Safe Z (`PART_Z + SAFE_Z`). Nothing offsets it.
2. Level at Safe Z to above the cycle's first stud.
3. Straight down to the Search Height (`PART_Z + SEARCH_Z`).
4. `weld.lua`: search down from there, press, weld, then retract straight up to
   Retract Z (`PART_Z + RETRACT_Z`, published as `Z_RETRACT`) and feed the next
   stud there.
5. Level at Retract Z to above the next stud, then step 3 again.

Retract Z became its own height on 2026-10-01. Before that, the head climbed all
the way back to Safe Z between every stud, and `retract_z` was where the recipe
stored the Search Height (now `search_z`; see the migration in
`_recipes_load()`). Until 2026-10-02 `weld.lua`'s retract went only back up to
the Search Height and fed there, just above the stud just welded, and
`WeldFlex.lua` lifted to Retract Z afterwards. The lift and the feed height now
belong to `weld.lua`. Heights must run Search Height ≤ Retract Z ≤ Safe Z;
`lua_builder.check_travel_heights` refuses anything else on save, at load and at
build. A Retract Z equal to the Search Height skips the descent.

After the last stud of a cycle, the head goes straight up to Safe Z and then
level into `homewf`. The one case that breaks the rule is a recipe whose Safe Z is not the
height `homewf` is taught at: the legs between home and the part then slope
between the two heights. Nothing reads `homewf`'s height to catch that yet.

The part designer's move-to-stud button (⌖) goes to the stud at Safe Z, not the
Search Height, so it clears fixtures too. Since 2026-09-25 (`5096d39`) it keeps
the rule as well: `ui_parts_goto` plans it with `point_moves.plan_offset_move`,
the Points page's straight up, level, straight down. It used to be a single
`PTP`, and that joint-space sweep swung the head into the arm.

## Where to go next

- How WeldFlex talks to the controller — transports, which signal comes from
  where, freshness rules, recovery — `docs/ROBOT_TELEMETRY.md` (authoritative)
- Flask/HTMX conventions, route naming, response patterns —
  `.claude/skills/weldflex-app/`
- Calling the vendor SDK, return-shape gotchas, error codes —
  `.claude/skills/fairino-sdk/`
- Windows dev box vs. Raspberry Pi kiosk, deploy pipeline —
  `.claude/skills/deployment-targets/`
- Vendor API reference — `docs/fairino-doc-en-readthedocs-io-en-latest.pdf`
  (**gitignored** — not in a fresh clone; copy it in from the Fairino download)
