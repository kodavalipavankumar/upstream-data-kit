{% materialization semantic_view, adapter='snowflake' %}
  {% call statement('main') %}
    create semantic view {{ this }} {{ sql }}
  {% endcall %}
  {{ return({'relations': [this]}) }}
{% endmaterialization %}
