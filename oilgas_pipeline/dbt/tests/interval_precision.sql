-- Independent of the derived hours column. Guard against integer Snowflake contracts.
select report_id, seq
from {{ ref('fct_drilling_activity') }}
where abs(duration_hours * 3600 - datediff('second', dtim_start_utc, dtim_end_utc)) > 0.000001
   or (duration_hours is null and dtim_start_utc is not null and dtim_end_utc is not null)
