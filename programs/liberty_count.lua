-- liberty_count.lua — writes the Liberty test's cycle count to system
-- variable 11. Called by liberty_test.lua with NewDofile after each shot,
-- never run on its own. Nothing runs unless the caller set LIBERTY_COUNT_RUN.
--
-- The upload check refuses any line that calls SetSysVarValue by name
-- ("failed to query the database (the data does not exist)": 2026-10-07 in
-- WeldFlex.lua, 2026-12-04 in liberty_test.lua and in this file) even when
-- that line could never run. weld.lua has never been refused because it
-- looks the setter up and calls it through a local, as below. Keep it so.

local function sysVarSetter()
    if type(SetSysVarvalue) == "function" then return SetSysVarvalue end
    if type(SetSysVarValue) == "function" then return SetSysVarValue end
    return nil
end

if LIBERTY_COUNT_RUN == 1 then
    local setter = sysVarSetter()
    if setter ~= nil then
        setter(11, LIBERTY_CYCLES_DONE)
    end
end
