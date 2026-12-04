-- liberty_count.lua — writes the Liberty test's cycle count to system
-- variable 11. Called by liberty_test.lua with NewDofile after each shot,
-- never run on its own.
--
-- The write lives here, not in liberty_test.lua, because the controller's
-- upload check executes a program's code, and a system-variable write fails
-- in that check ("failed to query the database", 2026-10-07 and 2026-12-04)
-- even though it works in a real run. weld.lua writes 11/12 the same way.
-- Nothing below runs unless the caller set LIBERTY_COUNT_RUN = 1.

if LIBERTY_COUNT_RUN == 1 then
    if type(SetSysVarvalue) == "function" then
        SetSysVarvalue(11, LIBERTY_CYCLES_DONE)
    elseif type(SetSysVarValue) == "function" then
        SetSysVarValue(11, LIBERTY_CYCLES_DONE)
    end
end
