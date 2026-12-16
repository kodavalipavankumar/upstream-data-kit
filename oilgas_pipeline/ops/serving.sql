-- Apply after ai/control_plane/install.sql under the managed schema owner.
-- Additive columns deliberately leave legacy unsigned observations unqualified.
DROP PROCEDURE IF EXISTS OILGAS_OPS.CONTROL_PLANE.MOVE_ROUTE(VARCHAR,VARCHAR,VARCHAR,VARCHAR,VARCHAR);
CREATE TABLE IF NOT EXISTS OILGAS_OPS.CONTROL_PLANE.HARNESS_POLICY
 (harness_hash varchar not null, approved_at timestamp_ltz default current_timestamp());
CREATE TABLE IF NOT EXISTS OILGAS_OPS.CONTROL_PLANE.ROUTE_SMOKE
 (operation_id varchar, digest varchar, evidence_hash varchar, checked_at timestamp_ltz default current_timestamp());
CREATE TABLE IF NOT EXISTS OILGAS_OPS.CONTROL_PLANE.ROUTE_AUTHORIZATIONS
 (operation_id varchar not null, action_name varchar not null, expected_prior varchar, prior_digest varchar,
  requested varchar not null, request_digest varchar not null, dispatch_hash varchar not null, expires_at timestamp_tz not null);
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS ADD COLUMN IF NOT EXISTS REQUEST_DIGEST varchar;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS ADD COLUMN IF NOT EXISTS PRIOR_DIGEST varchar;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.VALIDATION_ATTESTATION ADD COLUMN IF NOT EXISTS OBSERVED_DEFINITION variant;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.VALIDATION_ATTESTATION ADD COLUMN IF NOT EXISTS EXPIRES_AT timestamp_tz;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.VALIDATION_ATTESTATION ADD COLUMN IF NOT EXISTS REVISION number;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.VALIDATION_ATTESTATION ADD COLUMN IF NOT EXISTS PRIMARY_HASH varchar;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.VALIDATION_ATTESTATION ADD COLUMN IF NOT EXISTS PREVIOUS_HASH varchar;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.HARNESS_POLICY ADD COLUMN IF NOT EXISTS RELEASE_DIGEST varchar;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.HARNESS_POLICY ADD COLUMN IF NOT EXISTS REVISION number;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.HARNESS_POLICY ADD COLUMN IF NOT EXISTS CONTROL_HASH varchar;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.HARNESS_POLICY ADD COLUMN IF NOT EXISTS SERVING_HASH varchar;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.HARNESS_POLICY ADD COLUMN IF NOT EXISTS BUILD_COMMIT varchar;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.HARNESS_POLICY ADD COLUMN IF NOT EXISTS PREVIOUS_HASH varchar;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.HARNESS_POLICY ADD COLUMN IF NOT EXISTS EXPIRES_AT timestamp_tz;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.HARNESS_POLICY ADD COLUMN IF NOT EXISTS DISPATCH_HASH varchar;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE ADD COLUMN IF NOT EXISTS VERIFY_OP varchar;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE ADD COLUMN IF NOT EXISTS VERIFY_BY timestamp_tz;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.ROUTE_SMOKE ADD COLUMN IF NOT EXISTS LANE varchar;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.ROUTE_SMOKE ADD COLUMN IF NOT EXISTS ACTOR varchar;

CREATE OR REPLACE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.VALIDATED_IDS COPY GRANTS AS
 select release_id,digest,harness_hash,revision,evidence_hash,primary_hash,previous_hash,recorded_at,expires_at,actor
 from OILGAS_OPS.CONTROL_PLANE.VALIDATION_ATTESTATION;
CREATE OR REPLACE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.SMOKE_IDS COPY GRANTS AS
 select operation_id,digest,evidence_hash,lane,actor from OILGAS_OPS.CONTROL_PLANE.ROUTE_SMOKE;

-- Select the latest approved revision per seal, never fall back after revocation.
CREATE OR REPLACE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.CURRENT_POLICY COPY GRANTS AS
with revisions as (
 select *, count(*) over(partition by release_digest,revision) as copies,
   count(*) over(partition by release_digest) as approved
 from OILGAS_OPS.CONTROL_PLANE.HARNESS_POLICY where release_digest is not null
 qualify revision=max(revision) over(partition by release_digest)
)
select p.* from revisions p
where p.copies=1 and p.approved=p.revision and p.approved_at<=current_timestamp()
 and p.expires_at>current_timestamp()
 and regexp_like(p.dispatch_hash,'[a-f0-9]{64}') and regexp_like(p.harness_hash,'[a-f0-9]{64}')
 and not exists(select 1 from OILGAS_OPS.CONTROL_PLANE.CURRENT_REVOCATIONS r
                 where r.object_hash in (p.harness_hash,p.dispatch_hash,p.release_digest));

CREATE OR REPLACE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.CANDIDATE_RELEASE COPY GRANTS AS
with single_manifest as (
 select release_id,digest,definition
 from OILGAS_OPS.CONTROL_PLANE.SEALED_RELEASE_MANIFEST
 qualify count(*) over(partition by release_id)=1
)
select m.release_id,m.digest,m.definition,p.harness_hash,p.revision,p.previous_hash,p.approved_at,p.expires_at,
 'OILGAS_GOLD_PROD.AI_'||m.release_id||'.MASTER_ORCHESTRATOR!'||m.definition:master_version::varchar as endpoint
from single_manifest m
join OILGAS_OPS.CONTROL_PLANE.CURRENT_POLICY p
 on m.digest=p.release_digest and m.definition:commit::varchar=p.build_commit
 and m.definition:runtime:build_commit::varchar=p.build_commit
 and m.definition:runtime:serving::varchar=p.serving_hash
 and m.definition:runtime:control::varchar=p.control_hash
where try_to_number(substr(m.release_id,2))>8
  and regexp_like(m.release_id,'R[0-9]{4,10}')
  and regexp_like(m.digest,'[0-9a-f]{64}')
  and regexp_like(m.definition:master_version::varchar,'VERSION[$][1-9][0-9]*')
  and m.definition:master_version::varchar <> 'VERSION$1'
  and m.definition:environment::varchar='PROD'
  and m.definition:release::varchar=m.release_id
  and regexp_like(m.definition:source::varchar,'[0-9a-f]{64}')
  and regexp_like(m.definition:corpus::varchar,'[0-9a-f]{64}')
  and regexp_like(m.definition:runtime:serving::varchar,'[a-f0-9]{64}')
  and m.definition:ready::boolean
  and m.definition:sealed::boolean
  and array_size(m.definition:dependencies)>0
  and (select count(*) from OILGAS_OPS.CONTROL_PLANE.DATA_SNAPSHOT_INVENTORY i
              where i.snapshot_hash=m.definition:source::varchar)=1
  and exists (select 1 from OILGAS_OPS.CONTROL_PLANE.DATA_SNAPSHOT_INVENTORY i
              where i.snapshot_hash=m.definition:source::varchar and i.frozen)
  and not exists (
      select 1 from OILGAS_OPS.CONTROL_PLANE.CURRENT_REVOCATIONS r
      where r.object_hash in (m.digest,m.definition:source::varchar,m.definition:corpus::varchar)
         or array_contains(to_variant(r.object_hash),m.definition:dependencies::array)
  );


CREATE OR REPLACE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.ELIGIBLE_RELEASE COPY GRANTS AS
with history as (
 select a.*,count(*) over(partition by digest,revision) as copies,
 count(*) over(partition by digest) as observations,
 count(*) over(partition by evidence_hash) as evidence_uses,
 count(*) over(partition by primary_hash) as primary_uses,
 lag(evidence_hash) over(partition by digest order by revision) as prior_evidence
 from OILGAS_OPS.CONTROL_PLANE.VALIDATION_ATTESTATION a
)
select m.release_id,m.digest,m.endpoint,a.evidence_hash
from OILGAS_OPS.CONTROL_PLANE.CANDIDATE_RELEASE m
join history a on m.release_id=a.release_id and m.digest=a.digest and m.definition=a.observed_definition
 and a.harness_hash=m.harness_hash and a.revision=m.revision
where a.copies=1 and a.observations=a.revision and a.evidence_uses=1 and a.primary_uses=1
 and equal_null(a.previous_hash,m.previous_hash) and equal_null(a.previous_hash,a.prior_evidence)
 and a.actor='OILGAS_VALIDATOR_SVC' and a.recorded_at>=m.approved_at and a.recorded_at<=current_timestamp()
 and a.expires_at>current_timestamp() and a.expires_at<=m.expires_at
 and regexp_like(a.evidence_hash,'[0-9a-f]{64}') and regexp_like(a.primary_hash,'[0-9a-f]{64}')
 and not exists(select 1 from OILGAS_OPS.CONTROL_PLANE.CURRENT_REVOCATIONS r
                 where r.object_hash in (a.evidence_hash,a.primary_hash));

CREATE TABLE IF NOT EXISTS OILGAS_OPS.CONTROL_PLANE.CALLER_POLICY
 (account_locator varchar not null,principal varchar not null,role_name varchar not null,
  tenant_id varchar not null,scope_name varchar not null,lane varchar not null,
  release_digest varchar not null,policy_hash varchar not null,expires_at timestamp_ltz not null);
CREATE OR REPLACE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.CALLER_ENTITLEMENTS COPY GRANTS AS
select tenant_id,scope_name,policy_hash,release_digest,lane
from OILGAS_OPS.CONTROL_PLANE.CALLER_POLICY p
where account_locator=current_account() and principal=current_user() and role_name=current_role()
  and expires_at>current_timestamp()
  and ((lane='validation' and role_name='OILGAS_VALIDATOR' and principal='OILGAS_VALIDATOR_SVC')
    or (lane='active' and role_name='OILGAS_PROD_CONSUMER' and principal='OILGAS_PROD_CONSUMER_SVC'))
  and not exists (select 1 from OILGAS_OPS.CONTROL_PLANE.CURRENT_REVOCATIONS r
                   where r.object_hash=p.policy_hash or r.object_hash=p.release_digest);


CREATE OR REPLACE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.VALIDATION_ROUTE COPY GRANTS AS
select m.release_id,m.digest,m.endpoint
from OILGAS_OPS.CONTROL_PLANE.CANDIDATE_RELEASE m
where current_user()='OILGAS_VALIDATOR_SVC' and current_role()='OILGAS_VALIDATOR'
 and exists(select 1 from OILGAS_OPS.CONTROL_PLANE.CALLER_ENTITLEMENTS p
  where p.lane='validation' and p.release_digest=m.digest and p.policy_hash=m.definition:runtime:policy::varchar)
qualify count(*) over ()=1;

CREATE OR REPLACE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.CONSUMER_ROUTE COPY GRANTS AS
select a.release_id,a.digest,a.endpoint
from (select * from OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE where environment='PROD'
      qualify count(*) over ()=1) a
join OILGAS_OPS.CONTROL_PLANE.ELIGIBLE_RELEASE e
  on a.release_id=e.release_id and a.digest=e.digest and a.endpoint=e.endpoint
where a.pending_op is null and ((a.verify_op is null and a.verify_by is null)
    or (a.verify_op is not null and a.verify_by>current_timestamp()))
qualify count(*) over ()=1;

CREATE OR REPLACE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.CANARY_ROUTE COPY GRANTS AS
select a.release_id,a.digest,a.endpoint,a.pending_op as operation_id
from (select * from OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE where environment='PROD'
      qualify count(*) over ()=1) a
join OILGAS_OPS.CONTROL_PLANE.ELIGIBLE_RELEASE e
  on a.release_id=e.release_id and a.digest=e.digest and a.endpoint=e.endpoint
join OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS o
  on a.pending_op=o.operation_id and o.request_digest=a.digest and o.phase='COMMIT'
join OILGAS_OPS.CONTROL_PLANE.ROUTE_AUTHORIZATIONS x
  on o.operation_id=x.operation_id and x.expires_at>current_timestamp()
where current_user()='OILGAS_PROD_CONSUMER_SVC' and current_role()='OILGAS_PROD_CONSUMER'
qualify count(*) over ()=1;

CREATE OR REPLACE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.OBSERVED_ROUTES COPY GRANTS AS
select release_id,digest,endpoint,'validation' as lane,'' as operation_id from OILGAS_OPS.CONTROL_PLANE.VALIDATION_ROUTE
union all
select release_id,digest,endpoint,'active' as lane,'' as operation_id from OILGAS_OPS.CONTROL_PLANE.CONSUMER_ROUTE
where current_user()='OILGAS_VALIDATOR_SVC' and current_role()='OILGAS_VALIDATOR'
union all
select a.release_id,a.digest,a.endpoint,'canary' as lane,a.pending_op as operation_id
from (select * from OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE where environment='PROD'
      qualify count(*) over ()=1) a
join OILGAS_OPS.CONTROL_PLANE.ELIGIBLE_RELEASE e
  on a.release_id=e.release_id and a.digest=e.digest and a.endpoint=e.endpoint
join OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS o
  on a.pending_op=o.operation_id and o.request_digest=a.digest and o.phase='COMMIT'
join OILGAS_OPS.CONTROL_PLANE.ROUTE_AUTHORIZATIONS x
  on o.operation_id=x.operation_id and x.expires_at>current_timestamp()
where current_user()='OILGAS_VALIDATOR_SVC' and current_role()='OILGAS_VALIDATOR'
qualify count(*) over ()=1;

-- COMMIT switches the isolated canary only. CONFIRM exposes the tested graph for
-- the dispatch window. VERIFY makes it durable only after independent live smoke.
CREATE OR REPLACE PROCEDURE OILGAS_OPS.CONTROL_PLANE.MOVE_ROUTE_V2(
  op_id varchar, expected_id varchar, next_id varchar, next_digest varchar, action_name varchar, prior_hash varchar)
COPY GRANTS
returns varchar language sql execute as owner as
$$
declare
  conflict exception (-20001, 'Route gate rejected');
  touched integer;
  n integer;
  pinned varchar;
  deadline timestamp_tz;
  required_lane varchar;
  previous_phase varchar;
  previous_time timestamp_ltz;
  starting_action varchar;
begin
  begin transaction;
  if ((expected_id is null and prior_hash is not null)
      or (expected_id is not null and (prior_hash is null or not regexp_like(prior_hash,'[a-f0-9]{64}')))
      or op_id is null or not regexp_like(op_id,'[a-zA-Z0-9_-]{1,64}')
      or next_id is null or next_digest is null or equal_null(next_id,expected_id)
      or action_name is null or action_name not in ('PREPARE','ROLLBACK','COMMIT','ABORT','QUARANTINE','CONFIRM','VERIFY')) then
    raise conflict;
  end if;
  select count(*),max(x.expires_at),max(x.action_name) into :n,:deadline,:starting_action
  from OILGAS_OPS.CONTROL_PLANE.ROUTE_AUTHORIZATIONS x
  where x.operation_id=:op_id and equal_null(x.expected_prior,:expected_id) and equal_null(x.prior_digest,:prior_hash)
    and x.requested=:next_id and x.request_digest=:next_digest and regexp_like(x.dispatch_hash,'[a-f0-9]{64}')
    and (:action_name in ('ABORT','QUARANTINE') or not exists (
      select 1 from OILGAS_OPS.CONTROL_PLANE.CURRENT_REVOCATIONS r where r.object_hash=x.dispatch_hash));
  if (n<>1 or (deadline<=current_timestamp() and action_name not in ('ABORT','QUARANTINE'))) then raise conflict; end if;
  if (action_name not in ('ABORT','QUARANTINE')) then
    select count(*),max(endpoint) into :n,:pinned
    from OILGAS_OPS.CONTROL_PLANE.ELIGIBLE_RELEASE where release_id=:next_id and digest=:next_digest;
    if (n<>1) then raise conflict; end if;
  end if;
  if (action_name in ('PREPARE','ROLLBACK')) then
    if (action_name<>starting_action) then raise conflict; end if;
    update OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE set pending_op=:op_id
     where environment='PROD' and pending_op is null and verify_op is null and verify_by is null
       and equal_null(release_id,:expected_id) and equal_null(digest,:prior_hash);
    touched:=SQLROWCOUNT;
    if (touched<>1) then raise conflict; end if;
    select count(*) into :n from OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS where operation_id=:op_id;
    if (n<>0) then raise conflict; end if;
    if (action_name='PREPARE') then
      select count(*) into :n from OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS
        where requested=:next_id and phase='COMMIT';
      if (n<>0) then raise conflict; end if;
    else
      select count(*) into :n from OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS
        where requested=:next_id and request_digest=:next_digest and phase='VERIFY';
      if (n=0 or expected_id is null) then raise conflict; end if;
    end if;
  else
    select count(*),max(recorded_at) into :n,:previous_time
    from OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS
    where operation_id=:op_id and equal_null(expected_prior,:expected_id) and equal_null(prior_digest,:prior_hash)
      and requested=:next_id and request_digest=:next_digest;
    select max(phase) into :previous_phase from OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS
      where operation_id=:op_id and recorded_at=:previous_time;
    if (previous_phase is null or not (
         (n=1 and previous_phase=starting_action and action_name in ('COMMIT','ABORT')) or
         (n=2 and previous_phase='COMMIT' and action_name in ('CONFIRM','QUARANTINE')) or
         (n=3 and previous_phase='CONFIRM' and action_name in ('VERIFY','QUARANTINE')))) then
      raise conflict;
    end if;
    if (action_name in ('COMMIT','CONFIRM','VERIFY')) then
      required_lane:=case when action_name='COMMIT' then 'validation' when action_name='CONFIRM' then 'canary' else 'active' end;
      select count(*) into :n from OILGAS_OPS.CONTROL_PLANE.ROUTE_SMOKE s
      where s.operation_id=:op_id and s.digest=:next_digest and s.lane=:required_lane
        and s.checked_at>=:previous_time and s.actor='OILGAS_VALIDATOR_SVC' and regexp_like(s.evidence_hash,'[0-9a-f]{64}')
        and not exists(select 1 from OILGAS_OPS.CONTROL_PLANE.ROUTE_SMOKE t
                       where t.evidence_hash=s.evidence_hash and (t.operation_id<>s.operation_id or t.lane<>s.lane));
      if (n<>1) then raise conflict; end if;
    end if;
    if (action_name='ABORT') then
      update OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE set pending_op=null
       where environment='PROD' and pending_op=:op_id and verify_op is null
         and equal_null(release_id,:expected_id) and equal_null(digest,:prior_hash);
      touched:=SQLROWCOUNT;
    elseif (action_name='COMMIT') then
      update OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE set release_id=:next_id,digest=:next_digest,endpoint=:pinned
       where environment='PROD' and pending_op=:op_id and verify_op is null
         and equal_null(release_id,:expected_id) and equal_null(digest,:prior_hash);
      touched:=SQLROWCOUNT;
    elseif (action_name='CONFIRM') then
      update OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE set pending_op=null,verify_op=:op_id,verify_by=:deadline
       where environment='PROD' and pending_op=:op_id and verify_op is null
         and release_id=:next_id and digest=:next_digest and endpoint=:pinned;
      touched:=SQLROWCOUNT;
    elseif (action_name='VERIFY') then
      update OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE set verify_op=null,verify_by=null
       where environment='PROD' and pending_op is null and verify_op=:op_id and verify_by>current_timestamp()
         and release_id=:next_id and digest=:next_digest and endpoint=:pinned;
      touched:=SQLROWCOUNT;
    else
      update OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE set pending_op=null,verify_op=null,verify_by=null
       where environment='PROD' and (pending_op=:op_id or verify_op=:op_id) and release_id=:next_id and digest=:next_digest;
      touched:=SQLROWCOUNT;
      insert into OILGAS_OPS.CONTROL_PLANE.CURRENT_REVOCATIONS(object_hash,effective_at,reason)
       select :next_digest,current_timestamp(),'failed verification '||:op_id;
    end if;
    if (touched<>1) then raise conflict; end if;
  end if;
  insert into OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS
         (operation_id,expected_prior,requested,phase,actor,request_digest,prior_digest)
    select :op_id,:expected_id,:next_id,:action_name,current_user(),:next_digest,:prior_hash;
  commit;
  return action_name;
exception
  when other then
    rollback;
    raise;
end;
$$;
