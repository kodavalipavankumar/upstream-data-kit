{% macro reviewed_terms() -%}
    {% set items = var('approved_terms') %}
    {% if not modules.re.fullmatch('[0-9a-f]{64}', var('review_digest'))
          or not items or items is string or items | unique | list | length != items | length %}
        {{ exceptions.raise_compiler_error('Invalid review scope') }}
    {% endif %}
    {%- for term in items -%}
        {% if not modules.re.fullmatch('[a-z][a-z0-9_]*', term) %}
            {{ exceptions.raise_compiler_error('Invalid approved term') }}
        {% endif %}
        '{{ term }}'{{ ',' if not loop.last }}
    {%- endfor %}
{%- endmacro %}
