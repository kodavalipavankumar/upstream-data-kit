-- Install once under a protected owner. Never grant this schema to candidate roles.
CREATE SCHEMA OILGAS_OPS.CONTROL_PLANE WITH MANAGED ACCESS;
USE SCHEMA OILGAS_OPS.CONTROL_PLANE;
CREATE TABLE SEALED_RELEASE_MANIFEST (release_id varchar, digest varchar, definition variant, actor varchar, recorded_at timestamp_ltz default current_timestamp());
CREATE TABLE VALIDATION_ATTESTATION (release_id varchar, digest varchar, harness_hash varchar, evidence_hash varchar, actor varchar, recorded_at timestamp_ltz default current_timestamp());
CREATE TABLE DATA_SNAPSHOT_INVENTORY (snapshot_hash varchar, sources variant, as_of_day date, frozen boolean, reviewer varchar);
CREATE TABLE CURRENT_REVOCATIONS (object_hash varchar, effective_at timestamp_ltz, reason varchar);
CREATE TABLE RELEASE_OPERATIONS (operation_id varchar, expected_prior varchar, requested varchar, phase varchar, actor varchar, recorded_at timestamp_ltz default current_timestamp());
CREATE TABLE ACTIVE_RELEASE (environment varchar, release_id varchar, digest varchar, endpoint varchar, pending_op varchar);
INSERT INTO ACTIVE_RELEASE(environment) VALUES ('PROD');
-- Registry starts disabled. No consumer access until separately authorized and verified.
