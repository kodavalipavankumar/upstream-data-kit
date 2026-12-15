{% for model,keys in [('fct_production_monthly','wellbore_norm,month_start_date'),('rpt_source_coverage','source_group,classification,status'),('fct_drilling_sensor_daily','wellbore_norm,day_utc'),('fct_frac_stage','monitored_well,stage')] %}
select '{{ model }}' as bad_key from {{ ref(model) }} group by {{ keys }}
having count(*)>1 {% for field in keys.split(',') %} or {{ field }} is null {% endfor %}
{% if not loop.last %}union all{% endif %}
{% endfor %}
