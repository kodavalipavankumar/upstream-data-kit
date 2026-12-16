-- Apply once as controller owner after route.sql. No default entitlements.
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS ADD COLUMN PRIOR_DIGEST varchar;
ALTER TABLE OILGAS_OPS.CONTROL_PLANE.VALIDATION_ATTESTATION ADD COLUMN EXPIRES_AT timestamp_tz;
CREATE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.VALIDATED_IDS AS
 select release_id from OILGAS_OPS.CONTROL_PLANE.VALIDATION_ATTESTATION;
CREATE OR REPLACE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.ELIGIBLE_RELEASE COPY GRANTS AS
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
  where a.actor='OILGAS_VALIDATOR_SVC' and a.expires_at>current_timestamp()
    and regexp_like(a.evidence_hash,'[0-9a-f]{64}') and regexp_like(a.harness_hash,'[0-9a-f]{64}')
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

CREATE TABLE OILGAS_OPS.CONTROL_PLANE.CALLER_POLICY
 (account_locator varchar not null,principal varchar not null,role_name varchar not null,
  tenant_id varchar not null,scope_name varchar not null,lane varchar not null,
  release_digest varchar not null,policy_hash varchar not null,expires_at timestamp_ltz not null);
CREATE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.CALLER_ENTITLEMENTS AS
select tenant_id,scope_name,policy_hash,release_digest,lane
from OILGAS_OPS.CONTROL_PLANE.CALLER_POLICY p
where account_locator=current_account() and principal=current_user() and role_name=current_role()
  and expires_at>current_timestamp()
  and ((lane='validation' and role_name='OILGAS_VALIDATOR' and principal='OILGAS_VALIDATOR_SVC')
    or (lane='active' and role_name='OILGAS_PROD_CONSUMER'))
  and not exists (select 1 from OILGAS_OPS.CONTROL_PLANE.CURRENT_REVOCATIONS r
                   where r.object_hash=p.policy_hash or r.object_hash=p.release_digest);

-- Only the isolated validation identity sees prequalification and pending targets.
CREATE SECURE VIEW OILGAS_OPS.CONTROL_PLANE.VALIDATION_ROUTE AS
with single_manifest as (
 select release_id,digest,definition from OILGAS_OPS.CONTROL_PLANE.SEALED_RELEASE_MANIFEST
 qualify count(*) over(partition by release_id)=1
)
select m.release_id,m.digest,
 'OILGAS_GOLD_PROD.AI_'||m.release_id||'.MASTER_ORCHESTRATOR!'||m.definition:master_version::varchar as endpoint
from single_manifest m
where current_user()='OILGAS_VALIDATOR_SVC' and current_role()='OILGAS_VALIDATOR'
 and exists(select 1 from OILGAS_OPS.CONTROL_PLANE.CALLER_ENTITLEMENTS p
  where p.lane='validation' and p.release_digest=m.digest and p.policy_hash=m.definition:runtime:policy::varchar)
 and m.release_id not in ('R0001','R0002')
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

CREATE PROCEDURE OILGAS_OPS.CONTROL_PLANE.MOVE_ROUTE_V2(
  op_id varchar, expected_id varchar, next_id varchar, next_digest varchar, action_name varchar, prior_hash varchar)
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
  if ((expected_id is null and prior_hash is not null) or (expected_id is not null and (prior_hash is null or not regexp_like(prior_hash,'[a-f0-9]{64}'))) or op_id is null or not regexp_like(op_id,'[a-zA-Z0-9_-]{1,64}')
      or next_id is null or next_digest is null or equal_null(next_id,expected_id)
      or action_name is null or action_name not in ('PREPARE','ROLLBACK','COMMIT','ABORT')) then
    raise conflict;
  end if;
  if (action_name in ('PREPARE','ROLLBACK')) then
    update OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE
       set pending_op=:op_id
     where environment='PROD' and pending_op is null and equal_null(release_id,:expected_id) and equal_null(digest,:prior_hash);
    touched:=SQLROWCOUNT;
    if (touched<>1) then raise conflict; end if;
    select count(*) into :prior_count from OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS
       where operation_id=:op_id;
    if (prior_count<>0) then raise conflict; end if;
    if (action_name='PREPARE') then
      select count(*) into :prior_count from OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS
        where requested=:next_id and phase='COMMIT';
      if (prior_count<>0) then raise conflict; end if;
    end if;
    if (action_name='ROLLBACK') then
      select count(*) into :prior_count from OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS
       where requested=:next_id and request_digest=:next_digest and phase='COMMIT' and recorded_at is not null;
      if (prior_count=0) then raise conflict; end if;
    end if;
  else
    select count(*) into :prior_count from OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS
       where operation_id=:op_id and equal_null(expected_prior,:expected_id) and equal_null(prior_digest,:prior_hash)
         and requested=:next_id and request_digest=:next_digest and phase in ('PREPARE','ROLLBACK');
    if (prior_count<>1) then raise conflict; end if;
    select count(*) into :prior_count from OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS
      where operation_id=:op_id and phase in ('COMMIT','ABORT');
    if (prior_count<>0) then raise conflict; end if;
  end if;
  if (action_name='ABORT') then
    update OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE
       set pending_op=null
     where environment='PROD' and pending_op=:op_id and equal_null(release_id,:expected_id) and equal_null(digest,:prior_hash);
    touched:=SQLROWCOUNT;
    if (touched<>1) then raise conflict; end if;
  else
    select count(*),max(endpoint) into :eligible,:pinned
    from OILGAS_OPS.CONTROL_PLANE.ELIGIBLE_RELEASE
    where release_id=:next_id and digest=:next_digest
      and exists(select 1 from OILGAS_OPS.CONTROL_PLANE.SEALED_RELEASE_MANIFEST
        where release_id=:next_id and digest=:next_digest and regexp_like(definition:runtime:serving::varchar,'[a-f0-9]{64}'));
    if (eligible<>1) then raise conflict; end if;
    if (action_name='COMMIT') then
      select count(*) into :prior_count from OILGAS_OPS.CONTROL_PLANE.ROUTE_SMOKE s
      join OILGAS_OPS.CONTROL_PLANE.RELEASE_OPERATIONS o on s.operation_id=o.operation_id
      where s.operation_id=:op_id and s.digest=:next_digest and s.checked_at>=o.recorded_at
            and regexp_like(s.evidence_hash,'[0-9a-f]{64}');
      if (prior_count<>1) then raise conflict; end if;
      update OILGAS_OPS.CONTROL_PLANE.ACTIVE_RELEASE
         set release_id=:next_id,digest=:next_digest,endpoint=:pinned,pending_op=null
       where environment='PROD' and pending_op=:op_id and equal_null(release_id,:expected_id) and equal_null(digest,:prior_hash);
      touched:=SQLROWCOUNT;
      if (touched<>1) then raise conflict; end if;
    end if;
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
