select well_key from {{ ref('hfts2__well') }}
group by well_key having count(*)<>1
union all
select well_key from {{ ref('agg_frac_job_stage') }}
where match_status='MATCHED' and
 (length(api_10)<>10 or well_key<>'API:'||api_10 or mapped_stages is null or mapped_stages<=0
  or first_day is null or first_day<job_start_date or last_day>job_end_date or disclosure_id is null)
union all
select well_key from {{ ref('fct_frac_stage') }}
where hours_since_previous_stage<0
