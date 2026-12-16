{% if var('review_digest','') %}
select count(*) as observed
from {{ ref('glossary') }}
having count(*) <> {{ var('approved_terms') | length }}
  or count(distinct case when term_id in ({{ reviewed_terms() }})
    and status='approved' and role_scope='structured'
    and revision > 0 and effective_date <= {{ snapshot_date() }}
    and nullif(trim(definition),'') is not null
    and nullif(trim(source),'') is not null and nullif(trim(units),'') is not null
    and nullif(trim(grain),'') is not null then term_id end) <> {{ var('approved_terms') | length }}
{% elif var('release_id','') in ['R0007','R0008'] %}
select count(*) as observed
from {{ ref('glossary') }}
having count(*)<>11 or count(distinct term_id)<>11
  or count(case when term_id in ('period','water_cut','oil','reported_interruption','md','tvd','frac_job','job_water','supplier','stage','proxy')
    and status='approved' and approval='release-reviewed-v1' and approved_release='R0002'
    and role_scope='structured' and metric_version='v1' and revision=1
    and effective_date<={{ snapshot_date() }} and nullif(trim(definition),'') is not null
    and nullif(trim(source),'') is not null and nullif(trim(units),'') is not null
    and nullif(trim(grain),'') is not null then 1 end)<>11
{% else %}
select 1 where false
{% endif %}
