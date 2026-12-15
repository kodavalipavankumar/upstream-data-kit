{{ config(schema='KNOWLEDGE', materialized='table') }}
select t.*, b.logical_resource_id,b.field,b.metric_version,b.role_scope
from {{ ref('ont_term') }} t join {{ ref('ont_binding') }} b using(term_id)
where t.status='approved' and cast(t.effective_date as date)<={{ snapshot_date() }}
  and ((t.approval='release-reviewed-v1' and (t.approved_release='{{ var("release_id", "") }}' or {{ 'true' if target.name=='dev' else 'false' }}))
       or (t.approval='dev-review-v1' and {{ 'true' if target.name=='dev' else 'false' }})
       or {{ 'true' if target.type=='duckdb' else 'false' }})
