-- One row per Volve wellbore (wellbore_norm) across daily reports, production, WITSML wellbore objects, logs,
-- trajectories and documents, with what each source holds. Two WITSML feeds exported most wellbores under different uids,
-- so WITSML_WELLBORE has more rows than wellbores; this model has one.
with w as (
    select wellbore_norm, count(*) as witsml_wellbore_records, count(distinct uid) as witsml_uids, max(name) as witsml_name,
           max(name_well) as witsml_well_name, max(status_wellbore) as status_wellbore, max(purpose_wellbore) as purpose_wellbore,
           max(parent_wellbore) as parent_wellbore
    from {{ source('volve', 'WITSML_WELLBORE') }} group by wellbore_norm
), d as (
    select wellbore_norm, count(*) as ddr_reports, min(report_date) as first_report_date, max(report_date) as last_report_date,
           max(npd_wellbore_code_alias) as npd_wellbore_code_ddr
    from {{ source('volve', 'DDR_REPORT') }} group by wellbore_norm
), p as (
    select wellbore_norm, count(*) as production_days, min(prod_date) as first_prod_date, max(prod_date) as last_prod_date,
           max(npd_wellbore_name) as npd_wellbore_name, max(npd_wellbore_code) as npd_wellbore_code, max(npd_field_name) as field_name,
           max(well_type) as well_type
    from {{ source('volve', 'PRODUCTION_DAILY') }} group by wellbore_norm
), l as (
    select wellbore_norm, count(distinct log_key) as witsml_logs, sum(n_rows) as witsml_log_rows,
           count(distinct case when is_drilling_log then log_key end) as drilling_logs
    from {{ source('volve', 'WITSML_LOG_PART') }} group by wellbore_norm
), t as (
    select wellbore_norm, count(*) as trajectory_stations from {{ source('volve', 'WITSML_TRAJECTORY_STATION') }} group by wellbore_norm
), doc as (
    select wellbore_norm, count(*) as documents from {{ source('documents', 'DOCUMENT') }}
    where source_dataset = 'volve' and wellbore_norm is not null group by wellbore_norm
), k as (
    select wellbore_norm from w union select wellbore_norm from d union select wellbore_norm from p
    union select wellbore_norm from l union select wellbore_norm from t union select wellbore_norm from doc
)
select
    k.wellbore_norm,
    'VOLVE:' || k.wellbore_norm as well_key,
    coalesce(p.npd_wellbore_name, w.witsml_name, k.wellbore_norm) as wellbore_name,
    w.witsml_well_name,
    d.npd_wellbore_code_ddr,
    p.npd_wellbore_code,
    p.field_name,
    p.well_type,
    w.status_wellbore,
    w.purpose_wellbore,
    w.parent_wellbore,
    coalesce(w.witsml_wellbore_records, 0) as witsml_wellbore_records,
    coalesce(w.witsml_uids, 0) as witsml_uids,
    coalesce(d.ddr_reports, 0) as ddr_reports, d.first_report_date, d.last_report_date,
    coalesce(p.production_days, 0) as production_days, p.first_prod_date, p.last_prod_date,
    coalesce(l.witsml_logs, 0) as witsml_logs, coalesce(l.drilling_logs, 0) as drilling_logs, coalesce(l.witsml_log_rows, 0) as witsml_log_rows,
    coalesce(t.trajectory_stations, 0) as trajectory_stations,
    coalesce(doc.documents, 0) as documents_naming_wellbore
from k
left join w on w.wellbore_norm = k.wellbore_norm
left join d on d.wellbore_norm = k.wellbore_norm
left join p on p.wellbore_norm = k.wellbore_norm
left join l on l.wellbore_norm = k.wellbore_norm
left join t on t.wellbore_norm = k.wellbore_norm
left join doc on doc.wellbore_norm = k.wellbore_norm
where k.wellbore_norm is not null
