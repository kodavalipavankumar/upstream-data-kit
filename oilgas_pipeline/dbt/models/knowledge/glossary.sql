{{ config(schema='KNOWLEDGE', materialized='table') }}
select t.*, b.logical_resource_id,b.field,b.metric_version,b.role_scope
from {{ ref('ont_term') }} t join {{ ref('ont_binding') }} b using(term_id)
where t.status='approved' and cast(t.effective_date as date)<={{ snapshot_date() }}
{% if var('review_digest','') %}
  and t.term_id in ({{ reviewed_terms() }}) and b.role_scope='structured'
{% elif var('release_id','') in ['R0007','R0008'] %}
  and t.approval='release-reviewed-v1' and t.approved_release='R0002'
  and t.term_id in ('period','water_cut','oil','reported_interruption','md','tvd','frac_job','job_water','supplier','stage','proxy')
  and t.revision=1 and b.metric_version='v1' and b.role_scope='structured'
{% else %}
  and ((t.approval='release-reviewed-v1' and (t.approved_release='{{ var("release_id", "") }}' or {{ 'true' if target.name=='dev' else 'false' }}))
       or (t.approval='dev-review-v1' and {{ 'true' if target.name=='dev' else 'false' }})
       or {{ 'true' if target.type=='duckdb' else 'false' }})
{% endif %}
