{# volve__ddr_activity becomes DDR_ACTIVITY: silver keeps the bronze table names, in a schema per source. #}
{% macro generate_alias_name(custom_alias_name=none, node=none) -%}
    {%- if custom_alias_name -%}{{ custom_alias_name | trim }}
    {%- elif node.resource_type == 'model' -%}{{ node.name.split('__')[-1] }}
    {%- else -%}{{ node.name }}{%- endif -%}
{%- endmacro %}

{# Permanent URL of a staged document. Snowflake only; it needs the stage, which load_snowflake.py setup creates. #}
{% macro stage_file_url(path_column) -%}
    {%- if target.type == 'snowflake' and not var('release_id','') and not var('pr_id','') -%}build_stage_file_url({{ var('document_stage') }}, {{ path_column }})
    {%- else -%}cast(null as varchar){%- endif -%}
{%- endmacro %}
