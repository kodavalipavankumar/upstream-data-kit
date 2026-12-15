-- The conformed well dimension: one row per drilled hole (well or wellbore) across all five datasets.
-- US wells with an API number are keyed 'API:' + api_10, so an HFTS-2 well and its FracFocus disclosures share a row.
-- Others are keyed by dataset and the dataset's own id: VOLVE:<wellbore>, HFTS2:<well id>, NLOG:<uwi>, UT_GOM2:<hole>.
with ff as (
    select well_key, api_10, well_name, operator_name, state_name, county_name, latitude, longitude,
           count(*) over (partition by api_10) as fracfocus_disclosures
    from {{ ref('fracfocus__disclosure') }}
    where api_10 is not null
    qualify row_number() over (partition by api_10
                               order by case when date_quality = 'ok' then 0 else 1 end, job_start_date desc nulls last, disclosure_id desc) = 1
), hf as (
    select * from {{ ref('hfts2__well') }}
), us as (
    select
        coalesce(hf.well_key, ff.well_key) as well_key,
        case when hf.well_id is not null then 'hfts2' else 'fracfocus' end as source_dataset,
        coalesce(ff.well_name, hf.well_id) as well_name,
        coalesce(ff.api_10, hf.api_10) as api_10,
        ff.operator_name,
        'United States' as country,
        ff.state_name as state_province,
        ff.county_name,
        cast(null as varchar) as field_name,
        ff.latitude,
        ff.longitude,
        cast(null as varchar) as volve_wellbore_norm,
        hf.well_id as hfts_well_id,
        cast(null as varchar) as nlog_uwi,
        cast(null as varchar) as rig_hole,
        cast(null as varchar) as well_type,
        cast(null as varchar) as status_wellbore,
        cast(null as varchar) as purpose_wellbore,
        cast(null as varchar) as parent_wellbore,
        coalesce(ff.fracfocus_disclosures, 0) as fracfocus_disclosures
    from ff
    full outer join hf on hf.well_key = ff.well_key
), volve as (
    select well_key, 'volve', wellbore_name, cast(null as varchar), cast(null as varchar), 'Norway', cast(null as varchar), cast(null as varchar),
           coalesce(field_name, 'VOLVE'), cast(null as double), cast(null as double),
           wellbore_norm, cast(null as varchar), cast(null as varchar), cast(null as varchar),
           well_type, status_wellbore, purpose_wellbore, parent_wellbore, 0
    from {{ ref('volve__wellbore') }}
), nlog as (
    select 'NLOG:' || uwi, 'nlog', max(short_nm), cast(null as varchar), cast(null as varchar), 'Netherlands', cast(null as varchar), cast(null as varchar),
           cast(null as varchar), cast(null as double), cast(null as double),
           cast(null as varchar), cast(null as varchar), uwi, cast(null as varchar),
           cast(null as varchar), cast(null as varchar), cast(null as varchar), cast(null as varchar), 0
    from (select uwi, short_nm from {{ ref('nlog__poroperm') }} union all select uwi, short_nm from {{ ref('nlog__gas_sample') }}) n
    where uwi is not null
    group by uwi
), ut as (
    select 'UT_GOM2:' || hole, 'ut_gom2', max(expedition) || ' ' || hole, cast(null as varchar), cast(null as varchar), 'United States', cast(null as varchar), cast(null as varchar),
           max(site), cast(null as double), cast(null as double),
           cast(null as varchar), cast(null as varchar), cast(null as varchar), hole,
           cast(null as varchar), cast(null as varchar), cast(null as varchar), cast(null as varchar), 0
    from {{ ref('rig_operations__rig_telemetry') }}
    group by hole
)
select * from us
union all select * from volve
union all select * from nlog
union all select * from ut
