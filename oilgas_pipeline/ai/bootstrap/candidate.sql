-- Per-attempt roles must be disconnected from old candidates before reuse.
CREATE STAGE {{ db }}.OPS.WORK_{{ rid }} ENCRYPTION=(TYPE='SNOWFLAKE_SSE');
GRANT USAGE ON DATABASE {{ db }} TO ROLE {{ role }};
GRANT USAGE ON DATABASE OILGAS_SILVER_{{ env }} TO ROLE {{ role }};
GRANT USAGE ON SCHEMA {{ db }}.OPS TO ROLE {{ role }};
GRANT READ, WRITE ON STAGE {{ db }}.OPS.WORK_{{ rid }} TO ROLE {{ role }};
GRANT USAGE ON WAREHOUSE OILGAS_{{ env }}_QUERY_WH TO ROLE {{ role }};
{% for schema in schemas %}
CREATE SCHEMA {{ schema }} WITH MANAGED ACCESS;
GRANT USAGE, CREATE TABLE, CREATE VIEW ON SCHEMA {{ schema }} TO ROLE {{ role }};
{% endfor %}
GRANT CREATE SEMANTIC VIEW, CREATE AGENT, CREATE FUNCTION, CREATE PROCEDURE ON SCHEMA {{ db }}.AI_{{ rid }} TO ROLE {{ role }};
