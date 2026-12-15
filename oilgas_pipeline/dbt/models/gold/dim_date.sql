-- One row per calendar day, 1900-01-01 to 2030-12-31: covers every source date that passes its quality flag.
with d as (
    {{ dbt_utils.date_spine(datepart="day", start_date="cast('1900-01-01' as date)", end_date="cast('2031-01-01' as date)") }}
)
select
    cast(date_day as date) as date_day,
    extract(year from date_day) as year,
    extract(quarter from date_day) as quarter,
    extract(month from date_day) as month,
    extract(day from date_day) as day_of_month,
    dayofweek(date_day) as day_of_week,
    cast(date_trunc('month', date_day) as date) as month_start_date
from d
