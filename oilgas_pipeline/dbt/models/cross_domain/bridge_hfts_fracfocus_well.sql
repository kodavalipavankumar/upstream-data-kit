-- One candidate per monitored well and disclosure. Date overlap is only a proxy.
with stage_scope as (
    select well_key, monitored_well, count(*) as stage_rows,
           count(distinct stage) as mapped_stages,
           min(stage) as first_stage, max(stage) as last_stage,
           min(stage_date) as first_day, max(stage_date) as last_day,
           count(stage_date) as dated_rows
    from {{ ref('fct_frac_stage') }}
    group by well_key, monitored_well
), identity_check as (
    select well_id, count(distinct left(api_number,10)) as identifiers
    from {{ source('hfts2','LAS_FILE') }}
    where length(api_number)>=10 and translate(left(api_number,10),'0123456789','')=''
    group by well_id
), candidates as (
    select h.well_key, h.well_id as hfts_well_id, h.api_10, i.identifiers,
           j.disclosure_id, j.operator_name, j.job_start_date, j.job_end_date,
           j.date_quality, j.total_base_water_volume_gal, j.api_number,
           s.first_day, s.last_day, s.first_stage, s.last_stage,
           s.stage_rows, s.dated_rows, s.mapped_stages,
           case when j.date_quality='ok' and j.job_start_date<=s.last_day
                  and j.job_end_date>=s.first_day then 1 else 0 end as overlaps_window
    from {{ ref('hfts2__well') }} h
    left join identity_check i on i.well_id=h.well_id
    left join stage_scope s on s.well_key=h.well_key and s.monitored_well=h.well_id
    left join {{ ref('fct_frac_job') }} j on j.well_key=h.well_key and j.api_10=h.api_10
), counted as (
    select *, count(disclosure_id) over (partition by well_key) as candidate_count,
           sum(overlaps_window) over (partition by well_key) as overlaps_count,
           count(distinct api_number) over (partition by well_key) as api_variants
    from candidates
)
select *, 'LAS API10 + monitored well + disclosure dates v1' as evidence_method,
       'UTC stage day / disclosure calendar day, timezone unknown' as date_precision,
       case when identifiers>1 or api_variants>1 then 'AMBIGUOUS'
            when disclosure_id is null then 'UNMATCHED'
            when overlaps_count>1 then 'AMBIGUOUS'
            when coalesce(identifiers,0)<>1 or length(api_10)<>10 or translate(api_10,'0123456789','')<>''
              or well_key <> 'API:'||api_10 or mapped_stages is null or mapped_stages=0
              or mapped_stages<>stage_rows or dated_rows<>stage_rows
              or first_stage<>1 or last_stage<>mapped_stages
              or coalesce(date_quality,'unknown')<>'ok' or job_start_date is null or job_end_date is null
              or total_base_water_volume_gal is null or total_base_water_volume_gal<0 then 'INSUFFICIENT_EVIDENCE'
            when overlaps_window=0 then 'OUT_OF_PERIOD'
            when first_day<job_start_date or last_day>job_end_date then 'INSUFFICIENT_EVIDENCE'
            else 'MATCHED' end as match_status
from counted
