-- Admin review only. No users, secret creation, inheritance or consumer grants.
{% for name in ['DEV_AUTHOR','DEV_CI','PROD_DEPLOY','PROD_PROMOTE','PROD_CONSUMER','RELEASE_OWNER','VALIDATOR','DATA_LOADER','SECURITY_ADMIN','STRUCTURED_ONLY','DOCS_ONLY','DEV_VALIDATOR','GIT_SYNC','DEV_COMPARE','COST_READER'] %}
CREATE ROLE IF NOT EXISTS OILGAS_{{ name }};
{% endfor %}
CREATE DATABASE IF NOT EXISTS OILGAS_OPS;
GRANT USAGE, CREATE SCHEMA ON DATABASE OILGAS_OPS TO ROLE OILGAS_RELEASE_OWNER;
CREATE SCHEMA IF NOT EXISTS OILGAS_OPS.GIT WITH MANAGED ACCESS;
CREATE SCHEMA IF NOT EXISTS OILGAS_OPS.GIT_AUTH WITH MANAGED ACCESS;
CREATE DATABASE IF NOT EXISTS OILGAS_SILVER_{{ env }};
CREATE DATABASE IF NOT EXISTS {{ db }};
CREATE SCHEMA IF NOT EXISTS {{ db }}.OPS WITH MANAGED ACCESS;
CREATE SCHEMA IF NOT EXISTS {{ db }}.KNOWLEDGE WITH MANAGED ACCESS;
{% if env == 'DEV' %}
CREATE SCHEMA IF NOT EXISTS {{ db }}.SANDBOX WITH MANAGED ACCESS;
GRANT USAGE ON DATABASE {{ db }} TO ROLE OILGAS_DEV_AUTHOR;
GRANT USAGE, CREATE SEMANTIC VIEW, CREATE AGENT ON SCHEMA {{ db }}.SANDBOX TO ROLE OILGAS_DEV_AUTHOR;
{% endif %}
{% for kind in ['QUERY','INDEX'] %}
CREATE WAREHOUSE IF NOT EXISTS OILGAS_{{ env }}_{{ kind }}_WH WAREHOUSE_SIZE='XSMALL'
  AUTO_SUSPEND=60 AUTO_RESUME=FALSE INITIALLY_SUSPENDED=TRUE;
{% endfor %}
CREATE TABLE IF NOT EXISTS {{ db }}.KNOWLEDGE.KNOWLEDGE_REVIEW_QUEUE
  (candidate_id varchar, chunk_id varchar, evidence_span variant, candidate variant, state varchar, reviewer varchar, decision varchar, updated_at timestamp_ltz);
CREATE TABLE IF NOT EXISTS {{ db }}.KNOWLEDGE.APPROVED_REVISIONS
  (doc_id varchar, revision_id varchar, content_hash varchar, stage_path varchar, scope_name varchar, domain varchar,
   title varchar, publisher varchar, license_note varchar, release_id varchar, status varchar, effective_date date, reviewer varchar);
CREATE TABLE IF NOT EXISTS {{ db }}.KNOWLEDGE.REFERENCE_CHUNKS
  (revision_id varchar,content_hash varchar,chunk_id varchar,page_number integer,location varchar,chunk_index integer,chunk_text varchar);
CREATE TABLE IF NOT EXISTS {{ db }}.OPS.RELEASE_EVENTS
  (release_id varchar, attempt_id varchar, artifact_digest varchar, step varchar, status varchar, query_id varchar, recorded_at timestamp_ltz default current_timestamp());
CREATE TABLE IF NOT EXISTS {{ db }}.OPS.KNOWLEDGE_RELEASE_MANIFEST
  (release_id varchar, corpus_hash varchar, manifest variant, recorded_at timestamp_ltz default current_timestamp());
