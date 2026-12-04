-- liberty_test.lua — the Admin page's Liberty Test: a two-point fire cycle.
--
-- The Liberty welder gun is on the robot, wired to the weld-trigger output
-- (DO0). Each cycle: straight down from liberty_air to liberty_ground, settle,
-- fire, wait, straight back up. Both points are taught by hand on the
-- controller. The gun sends nothing back, so nothing is checked before firing.
-- Built by backend/lua_builder.py's build_liberty_test_lua(); never edit the
-- copy on the controller.

tool = 2
blend = -1
wobj = 2
speed = 10 --{{SPEED}}
SETTLE_MS = 500 --{{SETTLE_MS}}
AFTER_FIRE_MS = 1000 --{{AFTER_FIRE_MS}}
PULSE_MS = 250 --{{PULSE_MS}}
BOUNDARY_MS = 1500 --{{BOUNDARY_MS}}
DO_WELD = 0

-- WELD_ARMED, resolved once by lua_builder.RunMode. Published here and never
-- changed below. WELD_DI_CHECK is published too but nothing here reads it.
--{{RUN_MODE}}

--{{CYCLE_COUNT}}

-- The controller's own cycle count, in system variable 11: the number of
-- cycles whose shot is done. The host reads it, because the status feed shows
-- a program line for only about a frame and the line tracker misses a few
-- cycles in a hundred (live, 2026-12-04: 97 of 100). The builder sets
-- CYCLE_COUNTER = 1 only after the host has zeroed 11 and read it back:
-- writing a variable the controller doesn't have is an error.
CYCLE_COUNTER = 0 --{{CYCLE_COUNTER}}
SV_CYCLES_DONE = 11

local function setCyclesDone(n)
    if CYCLE_COUNTER ~= 1 then return end
    if type(SetSysVarValue) == "function" then
        SetSysVarValue(SV_CYCLES_DONE, n)
    elseif type(SetSysVarvalue) == "function" then
        SetSysVarvalue(SV_CYCLES_DONE, n)
    end
end

-- The trigger starts low: a run stopped mid-pulse could have left it high.
SetDO(DO_WELD, 0, 0, 0)
SPLCSetDO(DO_WELD, 0)

-- Clear any press-time collision thresholds a stopped weld left behind, then
-- move at the normal collision level, as the Points page does.
CustomCollisionDetectionEnd()
SetAnticollision(0, {3, 3, 3, 3, 3, 3}, 0)

-- Start from the air point. The page's Move to Air puts the head there first.
Lin(liberty_air, speed, -1, 0, 0)

for cycleIndex = 1, cycleCount do --{{LOOP_START}}
    Lin(liberty_ground, speed, -1, 0, 0)
    WaitMs(SETTLE_MS)

    if WELD_ARMED == 1 then
        print(string.format("[LIBERTY] Cycle %d/%d: firing DO%d for %d ms", cycleIndex, cycleCount, DO_WELD, PULSE_MS))
        SetDO(DO_WELD, 1, 0, 0)
        SPLCSetDO(DO_WELD, 1)
        WaitMs(PULSE_MS)
        SetDO(DO_WELD, 0, 0, 0)
        SPLCSetDO(DO_WELD, 0)
    else
        print(string.format("[LIBERTY] Cycle %d/%d: dry run, no fire", cycleIndex, cycleCount))
    end
    setCyclesDone(cycleIndex)

    -- The cycle counts here, once the shot is done. The status feed reports
    -- each line for only about a frame, so this marker, the lift and the
    -- boundary wait below are three chances to see the cycle end.
    WaitMs(AFTER_FIRE_MS) --{{CYCLE_MARKER}}
    Lin(liberty_air, speed, -1, 0, 0)

    WaitMs(BOUNDARY_MS)
    --{{GATE}}
end
