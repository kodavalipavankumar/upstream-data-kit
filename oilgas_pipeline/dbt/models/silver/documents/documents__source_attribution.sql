-- One row per source dataset: publisher, landing page and licence, for attribution.
select a.source_dataset, a.title, a.publisher, a.landing_url, a.license_note, a.operational_context,
       a.source_dataset in ('volve','fracfocus','ut_gom2','hfts2','nlog') as public_source_only
from {{ source('documents', 'SOURCE_ATTRIBUTION') }} a
