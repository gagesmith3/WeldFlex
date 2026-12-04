---
name: weldflex-app
description: What WeldFlex is for, plus the conventions for its own Flask app code — backend/app.py, backend/job_manager.py, backend/robot_service.py, backend/templates/**, backend/static/js/**. Use when asked what the app does or is supposed to do, and when adding or modifying any Flask route, HTMX partial/"/ui/<feature>/<action>" endpoint, template, module-level session-state dict, or robot_service.py wrapper method. Covers route/naming conventions (recipe-vs-part), the three response conventions (command-result toast, in-state-dict inline error, raw-status polling endpoint), the SDK-call wrapper pattern (_call/_unpack/_has_conn_error), the recipe data model, the job/run lifecycle and cycle counting, icon_safe()/_ICONS, and kiosk/touch CSS. A run now welds and returns home for real (2026-08-03) and has a dry-run path (2026-09-02) — the remaining gaps are no arming-confirmation step and pause_points still dead — and is the place to check before reviving or extending any calibration or recipe-library feature.
---

# WeldFlex Flask app — conventions

WeldFlex is a Flask + HTMX app (`backend/app.py`, `backend/robot_service.py`,
`backend/templates/**`) that drives a FAIRINO FR-16 cobot for stud welding,
running full-screen on a kiosk touchscreen (a 1280×800 panel at scale 1.6, so
800×500 CSS px). For the SDK calls
themselves (not how this app wraps them), see the `fairino-sdk` skill.

## What the app is for

Fairino's controller does the motion. WeldFlex owns everything around it: the
part library, generating the Lua program from a part, pushing it to the
controller, and owning the run so the operator never touches the teach pendant.
The operator flow is: pick a part → enter a cycle count → the job loads into the
Job Manager → hit Run → it runs that many cycles → it completes.

**`docs/ARCHITECTURE.md` is the source of truth for intent** — the four layers,
how a part becomes a program, job states, and what is not built yet. Read it
before designing a feature; this file only covers *how to write the code*.

A run now welds and returns home for real (since 2026-08-03 — see gotcha 7).
Two gaps remain, because plenty of the code reads as if they were done
(gotchas 7 and 9 below): there is no arming-confirmation step between loading a
live job and starting it, and `pause_points` is a dead field.

## App shape

- **Page routes**: `/operator/<name>` (renders a full page extending
  `base.html`) and `/manager/<tab>` (`part-designer`/`settings`/`reports`).
  Bare `/manager` redirects to `/manager/part-designer` — see
  `references/routes-and-templates.md` for the duplicate-route bug behind that.
- **HTMX partial/action endpoints**: `/ui/<feature>/<action>`, returning a
  `partials/*.html` fragment (or `partials/command_result.html`). Multi-word
  features are hyphenated (`tcp-calibrate`), not nested (`tcp/calibrate`).
- **Exceptions**: two flat `/ui/<verb>` routes remain (`/ui/connection`,
  `/ui/studs-preview`). The old flat run verbs (`/ui/run`, `/ui/pause`,
  `/ui/resume`, `/ui/stop`) are **gone** — running a job is now the `job`
  feature: `/ui/job/{load,start,pause,resume,continue,stop,clear,status,history}`.

## Running a job

`backend/job_manager.py` owns the current job — state, cycle count, controls and
history. `app.py`'s `/ui/job/*` routes are thin adapters over it; **no run state
lives in `app.py` any more**. Cycles advance on the manager's own monitor thread,
so a job keeps going with the kiosk tab closed. `backend/lua_builder.py` generates
`programs/WeldFlex.lua` (studs inlined, cycle count injected, marker line numbers
returned) as the single script uploaded to the controller.

Tests: `tests/` (pytest, `requirements-dev.txt`). `tools/stub_robot.py --cycle
LOOP_START:MARKER:CYCLES` scripts a `GetCurrentLine` feed for the cycle detector.

Full inventory and the dead-route/orphaned-template map:
`references/routes-and-templates.md`.

## Top gotchas

| # | Gotcha | Where |
|---|---|---|
| 1 | "recipe" (data layer) vs "part" (routes/UI) naming split — use **"part"** for any new route/UI, "recipe" only for JSON-storage helpers | `references/routes-and-templates.md` |
| 2 | `partials/current_job.html` renders the run **controls too**, not just the metrics — the buttons are state-driven, so they must arrive in the same swap as the state | `backend/templates/partials/current_job.html` |
| 3 | **`gate_mode="pause"` holds in the program, not from the host.** The gate is a `Pause()` instruction `lua_builder` emits at the gate line (skipped on the last cycle); the manager only watches for `program_state == "paused"`. Gating by host-issued `ProgramPause` was the original design and it did not stop the robot on hardware (2026-08-06) — it survives only as a backstop after the dwell expires. `gate_mode="di"` is built but **not commissioned**: `WELDFLEX_GATE_DI` is unknown, and the job manager has no `di` handling (the job reads `running` while the program waits on the input). The 8083 feed carries the DI level now (`robot_feed.di`), so reading the gate back is possible but unbuilt | `backend/lua_builder.py`, `references/state-and-session.md` |
| 4 | `icon_safe()` silently degrades to a plain circle for any unregistered icon name — no error | `references/routes-and-templates.md` |
| 5 | Two orphaned template groups remain (`partials/recipe_library.html`, `partials/status.html`) — don't build on them | `references/routes-and-templates.md` |
| 6 | `/operator/calibrate` + 6 `/ui/calibrate/*` routes are **not implemented** and, since 2026-09-24, no longer linked from `calibration.html` (the menu is Jog and Force Sensor, Points is on the home page; `/operator/tcp-calibrate` still exists but is unlinked too) — next planned feature | `references/state-and-session.md`, `fairino-sdk`'s `coordinate-calibration.md` |
| 7 | **A run's mode is two switches: Live/Dry per run, DI check on the recipe (always on for a customer part since `9e5677e`).** Since 2026-08-03 `WeldFlex.lua`'s cycle loop calls `weld.lua` per stud (`NewDofile("/fruser/weld.lua", 1, 1)`). Since 2026-09-14 `lua_builder.RunMode` resolves the mode once and both callers publish `WELD_ARMED` and `WELD_DI_CHECK` verbatim through `--{{RUN_MODE}}`; no Lua file derives them. `arm_mode` has **no default** at any layer: `/ui/job/load`, `/ui/single-shot/fire` and `/ui/liberty/start` return an error without one, and `JobManager.load()` requires it. `di_check` is a recipe field, forced `true` on every customer part (`_recipes_load` migrates it, part saves ignore it; the removed switch is at tag `archive/di-check-ui`). Only the Single Shot record can turn it off, which skips the DI0 wait and both DI1 checks, **live runs included** (owner decision; the welder profile and Liberty guards are gone). What still does not exist is a confirmation at the moment Run is pressed on a loaded live job. The job panel shows LIVE/DRY and DI OFF | `backend/lua_builder.py`, `programs/weld.lua`, `docs/ARCHITECTURE.md` |
| 8 | **`JobManager` runs more than customer parts.** `load()`/`_launch()` take a `kind` (`"part"` default, `"single_shot"`, `"liberty_test"`, anything else raises) that picks `build_weldflex_lua`, `build_single_shot_lua` or `build_liberty_test_lua`. `liberty_test` skips the F/T check and the `weld.lua` upload and checks its taught points and start pose instead. Everything downstream (monitor thread, `CycleTracker`, `partials/current_job.html`) is shared and kind-unaware. Adding another kind means extending `JOB_KINDS` and this branch, not forking a new manager | `backend/job_manager.py`, `references/routes-and-templates.md`'s `single-shot` section |
| 9 | **`pause_points` is a dead field** — written as `[]` on every recipe (two sites: `_single_shot_recipe()`/`ui_recipes_save()`), read by nothing. `lua_builder._stud_rows` consumes only `x`/`y`. Per-stud operator waits do **not** exist; `gate_mode` is per-*cycle* and is a different feature | `backend/app.py`, `backend/lua_builder.py` |
| 10 | **The weld interlock DI numbers are duplicated in Lua and Python and drift silently.** DI1 = stud on work, DI0 = ready/caps at charge — **not** interchangeable, and they were mapped backwards until 2026-07-28. A test parses both files and asserts they agree; change them together | `programs/weld.lua`, `backend/app.py`, `fairino-sdk`'s `io-and-force-torque.md` |
| 11 | **Nothing can read a Lua `print()`.** No such call exists in the SDK — program output reaches the pendant console only. Any "watch the program" feature is limited to RPC-observable state (program state, `GetCurrentLine`, force, DI) — and a Lua `error()` doesn't latch a controller fault either, so a program that fault-retracted looks like a clean stop from Python | `docs/ROBOT_TELEMETRY.md` |
| 12 | **`GetCurrentLine` reports the sub-file's lines inside a `NewDofile`'d chunk** (live 2026-07-28). Shipped unguarded with the 2026-08-03 weld.lua hookup — a marker line comparison with no ceiling banks a phantom cycle within the first second of any weld, so `pause` mode silently never gates. **Fixed 2026-08-06**: `CycleTracker(..., program_max_line=built.program_line_count)` ignores any sample past the caller program's own length. Caught live on `weld_faceplate.lua`; don't reintroduce a `CycleTracker(...)` call site that omits `program_max_line`. **The ceiling alone left a gap** — a weld.lua line between the marker and the caller's length still banked, and a 41-stud polygon run was marked completed 8 s in (2026-09-30). Since 2026-10-05 `lua_builder._pad_past_sub_file` numbers the marker past weld.lua's last line; keep that call before both builders' marker | `references/state-and-session.md`, `backend/job_manager.py`, `backend/lua_builder.py` |
| 13 | **"Connected" now means two different things — never gate a command on the wrong one.** The controller stops answering XML-RPC for the whole of a force operation while the port-8083 push keeps streaming (live 2026-08-03), so the channels are reported separately: `commands_available` (XML-RPC, the **only** correct gate for Run/Stop/anything that acts) vs `feed_streaming` (observation only). The `telemetry` state — amber `TELEMETRY`, detail "no commands" — is that window, and is expected, not a fault | `backend/robot_service.py`, `partials/connection_chips.html`, `docs/ROBOT_TELEMETRY.md` |
| 14 | **The job manager reads `get_universal_state()`** — `_monitor_body`'s `snap = self._robot.get_universal_state()` observes through the service's consolidated cache, so cycle counting takes its line from the 8083 feed and rides through the force-op outage with everything else. **This inverted in `f41dd0a`**: it previously read `self._robot.snapshot()` directly and stalled, and older notes (including earlier revisions of this row) say so. Consequence: changing `get_universal_state()` now *does* affect cycle counting — they are no longer separate paths | `backend/job_manager.py` |
| 15 | **Routes read caches; they never call the robot.** `robot.get_universal_state()` and `robot.ft_read()` issue no RPC at all — `ft_read` lost its XML-RPC fallback, so two stale caches render "no reading" rather than reaching for the wire. This is what makes `/ui/ft/stream` (SSE, 10 Hz, 4 concurrent slots, 30 s life) affordable; put an RPC back behind `/ui/ft/reading` and you have created 10 round trips a second per viewer. The only host-initiated traffic is the heartbeat, the telemetry sampler, and operator commands | `docs/ROBOT_TELEMETRY.md` "Host-side discipline", `references/routes-and-templates.md` |
| 16 | **Telemetry reads are bounded and abortable, on purpose.** The link has one SDK worker, so an operator pressing Stop queues behind whatever read is in flight. `weld_probe` therefore issues one `rpc_timeout`-capped call per sysvar slot instead of one batched dispatch, and aborts the whole sample on the first failure; `RobotLink.call()` drops a queued call whose caller already timed out. Don't "optimise" these back into a single long batch — the batch was the problem | `backend/robot_service.py`, `backend/robot_link.py` |
| 17 | **A part's stored stud X/Y are not robot offsets.** They are measured inward from the part's `origin_corner`. Only front-left, the taught `zerozero`, matches the robot's offsets. Any code that moves to a stud must resolve it through `part_origin.resolve_studs()`/`resolve_point()` first, as `lua_builder`, `JobManager.load` and `/ui/parts/goto` do. Passing `recipe["studs"]` straight into a `PointsOffsetEnable` is correct only for front-left parts, which is why it would pass every existing test. Every other corner needs its taught point (`zerozero_fr`/`_bl`/`_br`), read through `part_origin.read_corner_ref()` — `resolve_studs` refuses one without its `CornerRef` | `backend/part_origin.py`, `references/state-and-session.md` |

## Worked example: the jog feature

`/operator/jog` + `robot_service.py`'s `jog_step()`/`jog_stop()`/`jog_pose()`
(implemented and live-tested against a disconnected-robot test client this
session) is a complete, working reference for wiring a new SDK-backed feature
into this app end to end: page route → state-free polling partial → raw
status-code JS-driven action endpoints → `robot_service.py` methods following
the standard `_call`/`_unpack` pattern. See `references/robot-service-wrapper.md`
for the wrapper-layer detail and `references/error-handling-conventions.md`
for why `/ui/jog/move`/`/ui/jog/stop` return bare status codes instead of a
rendered partial (Pattern C — a deliberate deviation, not an oversight).

**Next planned feature**: work-object 3-point calibration should mirror the
already-working TCP 4-point flow. App-side pattern:
`references/state-and-session.md`. SDK calls: `fairino-sdk`'s
`references/coordinate-calibration.md`.

## Reference files

| File | Load this when... |
|---|---|
| `docs/ARCHITECTURE.md` (repo root, not this dir) | Designing a feature, or you need to know what the app is *for* rather than how its code is written — layers, the part→program build, job states, what isn't built yet |
| `references/routes-and-templates.md` | Adding a route, naming something recipe/part, or checking whether a template is live vs. orphaned |
| `references/state-and-session.md` | Building a multi-step wizard or session flow, touching the recipe data model, or changing anything about the run lifecycle / cycle counting |
| `references/error-handling-conventions.md` | Deciding how a new route should report success/failure |
| `references/robot-service-wrapper.md` | Adding a new method to `WeldFlexRobotService` |

Audit log of gaps found during investigation: `../../sdk-alignment-findings.md`.
