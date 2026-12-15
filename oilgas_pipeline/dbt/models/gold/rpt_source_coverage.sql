-- How every source file was handled, for lineage questions.
select source_group, classification, status, count(*) as files, sum(size_bytes) / 1e9 as size_gb
from {{ ref('control__source_file') }}
group by source_group, classification, status
