-- This is a well-level proxy. Coverage applies only to the published map.
select well_key, hfts_well_id, api_10, disclosure_id, operator_name, job_start_date, job_end_date,
       first_day, last_day, candidate_count, match_status, evidence_method, date_precision,
       total_base_water_volume_gal, mapped_stages,
       case when match_status='MATCHED' then total_base_water_volume_gal/nullif(mapped_stages,0) end
           as estimated_gal_per_mapped_stage,
       'Disclosed job gallons per distinct mapped stage. Treatment identity and pumped stage volumes unverified.' as limitation
from {{ ref('bridge_hfts_fracfocus_well') }}
