{% materialization semantic_view, adapter='snowflake' %}
  {# Production candidates always create into a new namespace. Only mutable DEV can be migrated. #}
  {% set mode = var('semantic_change', 'create') %}
  {% if mode not in ['create', 'alter', 'replace'] or (mode != 'create' and
         (target.name != 'dev' or this.database | upper != 'OILGAS_GOLD_DEV' or
          this.schema | upper != 'AI' ~ namespace_suffix() | upper)) %}
    {{ exceptions.raise_compiler_error('Invalid semantic change scope') }}
  {% endif %}
  {{ run_hooks(pre_hooks, inside_transaction=False) }}
  {% call statement('main') %}
    create {% if mode != 'create' %}or {{ mode }} {% endif %}semantic view {{ this }} {{ sql }}
    {% if mode == 'replace' %} copy grants {% endif %}
  {% endcall %}
  {% call statement('verify_semantic', fetch_result=True) %}
    describe semantic view {{ this }}
  {% endcall %}
  {% if not load_result('verify_semantic')['data'] %}
    {{ exceptions.raise_compiler_error('Semantic view description unavailable') }}
  {% endif %}
  {{ run_hooks(post_hooks, inside_transaction=False) }}
  {{ return({'relations': [this]}) }}
{% endmaterialization %}
