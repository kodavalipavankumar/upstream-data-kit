-- One row per FracFocus disclosure: a job-level summary, not pumping telemetry. Filter date_quality = 'ok' for trends.
-- disclosures_same_well_start > 1: several filings for one well and start date, none marked authoritative, so count
-- wells with COUNT(DISTINCT well_key). Operator names are as submitted.
select * from {{ ref('fracfocus__disclosure') }}
