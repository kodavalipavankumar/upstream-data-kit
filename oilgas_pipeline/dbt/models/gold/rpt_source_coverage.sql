-- How every source file was handled, for lineage questions.
select source_group, classification, status, count(*) as files, sum(size_bytes) / cast(1000000000 as double) as size_gb
from {{ ref('control__source_file') }}
group by source_group, classification, status
