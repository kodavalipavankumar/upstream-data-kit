with terms as (select term_id from {{ ref('ont_term') }}),
edges as (select * from {{ ref('ont_relationship') }})
select term_id from terms group by 1 having count(*)<>1
union all select from_term from edges where from_term not in (select term_id from terms)
union all select to_term from edges where to_term not in (select term_id from terms)
union all select term_id from {{ ref('ont_binding') }} where term_id not in (select term_id from terms)
union all select term_id from terms where term_id not in (select term_id from {{ ref('ont_binding') }})
union all select term_id from {{ ref('glossary') }} group by 1 having count(*)>1
union all select term_id from {{ ref('ont_binding') }} group by 1 having count(*)<>1
{% if var('enable_corpus', false) %}
union all select 'missing approved glossary' where not exists (select 1 from {{ ref('glossary') }})
{% endif %}
