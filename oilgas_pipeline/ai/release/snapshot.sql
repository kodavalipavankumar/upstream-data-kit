ALTER GIT REPOSITORY OILGAS_OPS.GIT.OILGAS_REPO FETCH;
LIST @OILGAS_OPS.GIT.OILGAS_REPO/commits/{{ sha }}/oilgas_pipeline/;
COPY FILES INTO @{{ db }}.OPS.WORK_{{ rid }}/source/
  FROM @OILGAS_OPS.GIT.OILGAS_REPO/commits/{{ sha }}/oilgas_pipeline/
  FILES = ({{ files }}) DETAILED_OUTPUT = TRUE;
