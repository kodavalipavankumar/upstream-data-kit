CREATE DBT PROJECT {{ db }}.OPS.DBT_{{ rid }}
  FROM '@{{ db }}.OPS.WORK_{{ rid }}/native_dbt/'
  DBT_VERSION = '{{ version }}';
EXECUTE DBT PROJECT {{ db }}.OPS.DBT_{{ rid }} ARGS = 'build --target {{ env }}';
