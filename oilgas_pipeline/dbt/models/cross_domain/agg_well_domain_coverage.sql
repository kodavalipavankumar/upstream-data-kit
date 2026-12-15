{% for fact,day in [('production_monthly','month_start_date'),('drilling_report','report_date'),('frac_job','job_start_date'),('frac_stage','stage_date')] %}
select well_key, '{{ fact }}' as domain_name, count(*) as records,
       min({{ day }}) as first_day, max({{ day }}) as last_day
from {{ ref('fct_' ~ fact) }}
where well_key is not null group by well_key
{% if not loop.last %}union all{% endif %}
{% endfor %}
