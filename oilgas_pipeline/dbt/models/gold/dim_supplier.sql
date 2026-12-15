-- One row per FracFocus supplier_key (supplier name with case, spacing and punctuation removed).
-- supplier is the most common spelling; spellings counts the variants merged. Different names for one company
-- (abbreviations, subsidiaries) are not merged. is_placeholder marks values that are not a supplier.
with spelling as (
    select supplier_key, upper(trim(supplier)) as supplier, count(*) as n
    from {{ ref('fracfocus__registry_ingredient') }}
    where supplier_key is not null
    group by supplier_key, upper(trim(supplier))
)
select
    supplier_key,
    supplier,
    count(*) over (partition by supplier_key) as spellings,
    supplier_key in ('INGREDIENTCONTAINER', 'LISTEDABOVE', 'OPERATOR') as is_placeholder
from spelling
qualify row_number() over (partition by supplier_key order by n desc, supplier) = 1
