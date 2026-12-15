CREATE AGENT {{ fqn }} FROM SPECIFICATION $$
{{ specification }}
$$;
SHOW VERSIONS IN AGENT {{ fqn }};
ALTER AGENT {{ fqn }} COMMIT;
SHOW VERSIONS IN AGENT {{ fqn }};
ALTER AGENT {{ fqn }} ADD VERSION FROM @{{ db }}.OPS.WORK_{{ rid }}/rendered/agents/{{ folder }}/;
SHOW VERSIONS IN AGENT {{ fqn }};
