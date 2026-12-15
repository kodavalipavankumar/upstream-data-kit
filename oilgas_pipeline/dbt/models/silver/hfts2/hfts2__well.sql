-- One row per HFTS-2 well id named anywhere in the HFTS-2 tables, with its API number from the LAS headers.
-- WELL_KEY is 'API:' + api_10 when the well has one (so it meets FracFocus), otherwise 'HFTS2:' + well id (B1H).
-- LAS api_number is junk on some B5PH files (the header text 'API NUMBER'); only 10+ digit values count.
with ids as (
    select well_id from {{ source('hfts2', 'LAS_FILE') }}
    union select well_id from {{ source('hfts2', 'SURVEY_STATION') }}
    union select well_id from {{ source('hfts2', 'ROCK_PROPERTY') }}
    union select monitored_well from {{ source('hfts2', 'FRACTURE_MAP') }}
    union select fiber_well from {{ source('hfts2', 'FIBER_FILE') }}
    union select treatment_well from {{ source('hfts2', 'FIBER_FILE') }}
), api as (
    select well_id, max(left(api_number, 10)) as api_10
    from {{ source('hfts2', 'LAS_FILE') }}
    where length(api_number) >= 10 and try_cast(left(api_number, 10) as bigint) is not null
    group by well_id
)
select
    i.well_id,
    a.api_10,
    coalesce('API:' || a.api_10, 'HFTS2:' || i.well_id) as well_key,
    i.well_id in (select well_id from {{ source('hfts2', 'LAS_FILE') }}) as has_las,
    i.well_id in (select well_id from {{ source('hfts2', 'SURVEY_STATION') }}) as has_survey,
    i.well_id in (select well_id from {{ source('hfts2', 'ROCK_PROPERTY') }}) as has_rock_property,
    i.well_id in (select monitored_well from {{ source('hfts2', 'FRACTURE_MAP') }}) as has_fracture_map,
    i.well_id in (select fiber_well from {{ source('hfts2', 'FIBER_FILE') }}) as is_fiber_well
from ids i
left join api a on a.well_id = i.well_id
where i.well_id is not null
