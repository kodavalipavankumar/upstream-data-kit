select well_key from {{ ref('agg_frac_job_stage') }}
group by well_key
having count(*) <> count(distinct disclosure_id) + max(case when disclosure_id is null then 1 else 0 end)
   or count(estimated_gal_per_mapped_stage)>1
   or sum(case when estimated_gal_per_mapped_stage is not null and
            (match_status<>'MATCHED' or mapped_stages<=0 or estimated_gal_per_mapped_stage<0
             or abs(estimated_gal_per_mapped_stage*mapped_stages-total_base_water_volume_gal)>0.1)
          then 1 else 0 end)>0
