{% macro snapshot_date() -%}
  {%- if var('as_of','') -%}
    cast('{{ var("as_of") }}' as date)
  {%- else -%}
    current_date
  {%- endif -%}
{%- endmacro %}

{% macro namespace_suffix() -%}
  {%- set rid = var('release_id','') -%}
  {%- set pr = var('pr_id','') | string -%}
  {%- if (rid and pr) or (rid and not modules.re.fullmatch('R[0-9]{4,10}', rid))
       or (pr and not modules.re.fullmatch('[1-9][0-9]{0,8}',pr)) -%}
    {{ exceptions.raise_compiler_error('Invalid release or PR identifier') }}
  {%- endif -%}
  {%- if var('as_of','') and not modules.re.fullmatch('[0-9]{4}-[0-9]{2}-[0-9]{2}', var('as_of')) -%}
    {{ exceptions.raise_compiler_error('Invalid snapshot date') }}
  {%- endif -%}
  {%- if target.type == 'snowflake' -%}
    {%- set allowed = {'dev':['OILGAS_DEV_CI','OILGAS_DEV_AUTHOR'], 'prod':['OILGAS_PROD_DEPLOY']} -%}
    {%- if target.role not in allowed.get(target.name,[]) or target.database != 'OILGAS_GOLD_' ~ (target.name | upper)
         or (target.name == 'prod' and not rid) or (target.role == 'OILGAS_DEV_CI' and not (pr or rid))
         or var('bronze_db') != 'OILGAS_BRONZE' or var('document_stage') != '@OILGAS_BRONZE.DOCUMENTS.SOURCE_DOCUMENTS' -%}
      {{ exceptions.raise_compiler_error('Target, role or source outside approved mapping') }}
    {%- endif -%}
    {%- if (rid or pr) and (not var('as_of','') or not modules.re.fullmatch('[a-f0-9]{64}',var('source_snapshot',''))) -%}
      {{ exceptions.raise_compiler_error('An approved snapshot digest and date are required') }}
    {%- endif -%}
  {%- elif target.type != 'duckdb' -%}
    {{ exceptions.raise_compiler_error('Unsupported target') }}
  {%- endif -%}
  {{- '_' ~ rid if rid else ('_PR_' ~ pr if pr else '') -}}
{%- endmacro %}

{% macro generate_database_name(custom_database_name=none, node=none) -%}
  {%- if target.type == 'duckdb' or not custom_database_name -%}
    {{ target.database }}
  {%- elif custom_database_name == 'OILGAS_SILVER_' ~ (target.name | upper) -%}
    {{ custom_database_name }}
  {%- else -%}
    {{ exceptions.raise_compiler_error('Invalid database') }}
  {%- endif -%}
{%- endmacro %}

{% macro generate_schema_name(custom_schema_name=none, node=none) -%}
    {{- ((custom_schema_name or target.schema) | trim) ~ namespace_suffix() -}}
{%- endmacro %}

{% macro evidence_hash(expr) -%}
    {%- if target.type == 'duckdb' -%}sha256({{ expr }}){%- else -%}sha2({{ expr }},256){%- endif -%}
{%- endmacro %}
