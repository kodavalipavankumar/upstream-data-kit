-- One row per source dataset: publisher, landing page and licence. Cite these when answering from the dataset.
select * from {{ ref('documents__source_attribution') }}
