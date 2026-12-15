-- One row per second per hole. Cleaning: adjacent daily workbooks both contain the midnight row, so a hole and
-- timestamp can appear twice in bronze; the row from the workbook of that day is kept.
select t.* exclude (load_task_id), 'UT_GOM2:' || t.hole as well_key
from {{ source('rig_operations', 'RIG_TELEMETRY') }} t
qualify t.ts_local is null
     or row_number() over (partition by t.hole, t.ts_local
                           order by case when t.report_day = cast(t.ts_local as date) then 0 else 1 end, t.source_rel_path, t.source_row) = 1
