-- One row per FracFocus registry record (disclosure x purpose x ingredient). A purpose row can have no ingredient.
-- supplier_key (case, spacing and punctuation removed) groups spelling variants; placeholder values are flagged in DIM_SUPPLIER, not dropped.
select
    i.disclosure_id,
    i.purpose_id,
    i.ingredients_id,
    i.trade_name,
    i.supplier,
    i.supplier_key,
    i.purpose,
    i.cas_number,
    i.ingredient_name,
    i.ingredient_common_name,
    i.percent_high_additive,
    i.percent_hf_job,
    i.mass_ingredient_lb,
    i.claimant_company,
    i.source_rel_path,
    i.source_record_no
from {{ source('fracfocus', 'REGISTRY_INGREDIENT') }} i
