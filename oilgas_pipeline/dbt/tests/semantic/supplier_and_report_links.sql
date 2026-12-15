select f.supplier_key as bad_key from {{ ref('fct_frac_ingredient') }} f
left join {{ ref('dim_supplier') }} s on f.supplier_key=s.supplier_key
where f.supplier_key is not null and s.supplier_key is null
union all
select a.report_id from {{ ref('fct_drilling_activity') }} a
left join {{ ref('fct_drilling_report') }} r on a.report_id=r.report_id and a.well_key=r.well_key
where r.report_id is null or a.duration_hours<0
