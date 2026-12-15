-- A duplicate would make the additive semantic metric overstate reported pounds.
-- Keep registry counts at their original grain and reject an unsafe mass projection.
select f.disclosure_id, f.purpose_id, f.ingredients_id, f.ingredient_name, f.mass_ingredient_lb
from {{ ref('fct_frac_ingredient') }} f
join {{ ref('dim_supplier') }} s on f.supplier_key=s.supplier_key
where f.date_quality='ok' and f.ingredients_id is not null and not s.is_placeholder
group by f.disclosure_id, f.purpose_id, f.ingredients_id, f.ingredient_name, f.mass_ingredient_lb
having count(*)>1
