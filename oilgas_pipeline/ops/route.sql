-- Historical V1 regression fixture only. Never install. Current installer
-- runs ai/control_plane/install.sql and ops/serving.sql via ai.control_plane.deploy.
-- Use only for registry-routed consumers. No caller receives direct table mutation.
-- This script confers no grants. One signed-off harness hash per reviewed policy.
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS ADD COLUMN REQUEST_DIGEST varchar;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.VALIDATION_ATTESTATION ADD COLUMN OBSERVED_DEFINITION variant;
CREATE TABLE OILGAS_OPS.CONTROL_PLANE.HARNESS_POLICY
  (harness_hash varchar not null, approved_at timestamp_ltz default current_timestamp());

CREATE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.ELIGIBLE_RELEASE AS
with single_manifest as (
  select release_id,digest,definition
  from OILGAS_OPS.CONTROL_PLANE.SEALED_RELEASE_MANIFEST
  qualify count(*) over (partition by release_id)=1
), wanted as (
  select harness_hash from OILGAS_OPS.CONTROL_PLANE.HARNESS_POLICY
  qualify count(*) over ()=1
), validated as (
  select a.release_id,a.digest,a.evidence_hash,a.recorded_at,a.observed_definition
  from OILGAS_OPS.CONTROL_PLANE.VALIDATION_ATTESTATION a
  join wanted w on a.harness_hash=w.harness_hash
  where regexp_like(a.evidence_hash,'[0-9a-f]{64}') and regexp_like(a.harness_hash,'[0-9a-f]{64}')
  qualify count(*) over (partition by a.release_id,a.digest)=1
)
select m.release_id,m.digest,
       'OILGAS_GOLD_PROD.AI_'||m.release_id||'.MASTER_ORCHESTRATOR!'||m.definition:master_version::varchar as endpoint,
       v.evidence_hash
from single_manifest m
join validated v on m.release_id=v.release_id and m.digest=v.digest and m.definition=v.observed_definition
where m.release_id not in ('R0001','R0002')
  and regexp_like(m.release_id,'R[0-9]{4,10}')
  and regexp_like(m.digest,'[0-9a-f]{64}')
  and regexp_like(m.definition:master_version::varchar,'VERSION[$][1-9][0-9]*')
  and m.definition:master_version::varchar <> 'VERSION$1'
  and m.definition:environment::varchar='PROD'
  and m.definition:release::varchar=m.release_id
  and regexp_like(m.definition:source::varchar,'[0-9a-f]{64}')
  and regexp_like(m.definition:corpus::varchar,'[0-9a-f]{64}')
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

CREATE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.CONSUMER_ROUTE AS
select a.release_id,a.digest,a.endpoint
from (select * from OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE where environment='PROD'
      qualify count(*) over ()=1) a
join OILGAS_OPS.CONTROL_PLANE.ELIGIBLE_RELEASE e
  on a.release_id=e.release_id and a.digest=e.digest and a.endpoint=e.endpoint
where a.environment='PROD' and a.pending_op is null
qualify count(*) over ()=1;

-- PREPARE makes the consumer route unavailable during the maintenance window.
-- COMMIT requires independently recorded smoke proof. ABORT restores only a still eligible prior target.
CREATE TABLE OILGAS_OPS.CONTROL_PLANE.ROUTE_SMOKE
  (operation_id varchar, digest varchar, evidence_hash varchar, checked_at timestamp_ltz default current_timestamp());

CREATE PROCEDURE OILGAS_OPS.CONTROL_PLANE.MOVE_ROUTE(
  op_id varchar, expected_id varchar, next_id varchar, next_digest varchar, action_name varchar)
returns varchar language sql execute as owner as
$$
declare
  conflict exception (-20001, 'Route gate rejected');
  touched integer;
  eligible integer;
  prior_count integer;
  pinned varchar;
begin
  begin transaction;
  if (op_id is null or not regexp_like(op_id,'[a-zA-Z0-9_-]{1,64}')
      or next_id is null or next_digest is null or equal_null(next_id,expected_id)
      or action_name is null or action_name not in ('PREPARE','ROLLBACK','COMMIT','ABORT')) then
    raise conflict;
  end if;
  if (action_name in ('PREPARE','ROLLBACK')) then
    update OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE
       set pending_op=:op_id
     where environment='PROD' and pending_op is null and equal_null(release_id,:expected_id);
    touched:=SQLROWCOUNT;
    if (touched<>1) then raise conflict; end if;
    select count(*) into :prior_count from OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS
       where operation_id=:op_id;
    if (prior_count<>0) then raise conflict; end if;
    if (action_name='ROLLBACK') then
      select count(*) into :prior_count from OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS
       where requested=:next_id and request_digest=:next_digest and phase='COMMIT' and recorded_at is not null;
      if (prior_count=0) then raise conflict; end if;
    end if;
  else
    select count(*) into :prior_count from OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS
       where operation_id=:op_id and equal_null(expected_prior,:expected_id)
         and requested=:next_id and request_digest=:next_digest and phase in ('PREPARE','ROLLBACK');
    if (prior_count<>1) then raise conflict; end if;
    select count(*) into :prior_count from OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS
      where operation_id=:op_id and phase in ('COMMIT','ABORT');
    if (prior_count<>0) then raise conflict; end if;
  end if;
  if (action_name='ABORT') then
    update OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE
       set pending_op=null
     where environment='PROD' and pending_op=:op_id and equal_null(release_id,:expected_id);
    touched:=SQLROWCOUNT;
    if (touched<>1) then raise conflict; end if;
  else
    select count(*),max(endpoint) into :eligible,:pinned
    from OILGAS_OPS.CONTROL_PLANE.ELIGIBLE_RELEASE
    where release_id=:next_id and digest=:next_digest;
    if (eligible<>1) then raise conflict; end if;
    if (action_name='COMMIT') then
      select count(*) into :prior_count from OILGAS_OPS.CONTROL_PLANE.ROUTE_SMOKE s
      join OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS o on s.operation_id=o.operation_id
      where s.operation_id=:op_id and s.digest=:next_digest and s.checked_at>=o.recorded_at
            and regexp_like(s.evidence_hash,'[0-9a-f]{64}');
      if (prior_count<>1) then raise conflict; end if;
      update OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE
         set release_id=:next_id,digest=:next_digest,endpoint=:pinned,pending_op=null
       where environment='PROD' and pending_op=:op_id and equal_null(release_id,:expected_id);
      touched:=SQLROWCOUNT;
      if (touched<>1) then raise conflict; end if;
    end if;
  end if;
  insert into OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS
         (operation_id,expected_prior,requested,phase,actor,request_digest)
    select :op_id,:expected_id,:next_id,:action_name,current_user(),:next_digest;
  commit;
  return action_name;
exception
  when other then
    rollback;
    raise;
end;
$$;
