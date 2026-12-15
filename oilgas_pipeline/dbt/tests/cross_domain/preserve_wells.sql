select well_key from {{ ref('hfts2__well') }}
except select well_key from {{ ref('agg_frac_job_stage') }}
