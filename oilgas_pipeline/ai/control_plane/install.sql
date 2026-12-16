-- Install or resume under a protected owner. Never grant this schema to candidate roles.
CREATE SCHEMA IF NOT EXISTS OILGAS_OPS.CONTROL_PLANE WITH MANAGED ACCESS;
USE SCHEMA OILGAS_OPS.CONTROL_PLANE;
CREATE TABLE IF NOT EXISTS SEALED_RELEASE_MANIFEST (release_id varchar, digest varchar, definition variant, actor varchar, recorded_at timestamp_ltz default current_timestamp());
CREATE TABLE IF NOT EXISTS VALIDATION_ATTESTATION (release_id varchar, digest varchar, harness_hash varchar, evidence_hash varchar, actor varchar, recorded_at timestamp_ltz default current_timestamp());
CREATE TABLE IF NOT EXISTS DATA_SNAPSHOT_INVENTORY (snapshot_hash varchar, sources variant, as_of_day date, frozen boolean, reviewer varchar);
CREATE TABLE IF NOT EXISTS CURRENT_REVOCATIONS (object_hash varchar, effective_at timestamp_ltz, reason varchar);
CREATE TABLE IF NOT EXISTS RELEASE_OPERATIONS (operation_id varchar, expected_prior varchar, requested varchar, phase varchar, actor varchar, recorded_at timestamp_ltz default current_timestamp());
CREATE TABLE IF NOT EXISTS ACTIVE_RELEASE (environment varchar, release_id varchar, digest varchar, endpoint varchar, pending_op varchar);
INSERT INTO ACTIVE_RELEASE(environment) SELECT 'PROD'
 WHERE NOT EXISTS (SELECT 1 FROM ACTIVE_RELEASE WHERE environment='PROD');
-- Registry starts disabled. No consumer access until separately authorized and verified.
