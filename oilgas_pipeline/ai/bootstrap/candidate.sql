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
GRANT USAGE ON DATABASE OILGAS_OPS TO ROLE {{ role }};
GRANT USAGE ON SCHEMA OILGAS_OPS.GIT TO ROLE {{ role }};
GRANT READ ON GIT REPOSITORY OILGAS_OPS.GIT.OILGAS_REPO TO ROLE {{ role }};
GRANT USAGE ON DATABASE OILGAS_BRONZE TO ROLE {{ role }};
{% for source, tables in bronze.items() %}
GRANT USAGE ON SCHEMA OILGAS_BRONZE.{{ source }} TO ROLE {{ role }};
{% for table in tables %}
GRANT SELECT ON TABLE OILGAS_BRONZE.{{ source }}.{{ table }} TO ROLE {{ role }};
{% endfor %}
{% endfor %}
GRANT READ ON STAGE OILGAS_BRONZE.DOCUMENTS.SOURCE_DOCUMENTS TO ROLE {{ role }};
