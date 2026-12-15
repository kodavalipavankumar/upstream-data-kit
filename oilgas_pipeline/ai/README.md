# Oil and gas AI implementation

The local suite and restricted Snowflake trial have both run. DEV includes versioned specialists, Search and managed MCP. Experimental PROD is a held validation candidate. Start with the acceptance report (retained locally), personal account inventory (retained locally) and [operator runbook](../docs/runbooks/OPERATIONS.md). The [architecture](../docs/architecture/SYSTEM_ARCHITECTURE.md) describes which integrations have run.

## Repeat local checks

Use Python 3.12 with the pipeline requirements installed. These PowerShell commands start in oilgas_pipeline. The original tests can run without the full datasets. Install the locked dbt_utils package with dbt deps from dbt if dbt_packages is absent. Keep the profile selector local.

~~~powershell
$py = (Resolve-Path .venv/Scripts/python.exe).Path
$dbt = (Resolve-Path .venv/Scripts/dbt.exe).Path
$env:DBT_SEND_ANONYMOUS_USAGE_STATS = 'false'
& $py -X utf8 -m unittest discover -s tests
& $py -X utf8 -m ai.ci.check
& $py -X utf8 -m ai.ci.targets
& $py -X utf8 docs/implementation/trace.py
~~~

The targets check uses synthetic credentials and dbt parse. No Snowflake connection is needed. Local full-data steps require the complete output of the existing parser, manifest, document copies and oilgas_local.duckdb. The sample ZIP cannot substitute for it. Parquet and document verification reads approximately 8.7 GB. The fingerprint covers all rows of each named mart only.

~~~powershell
& $py -X utf8 -m ai.release.snapshot --mart fct_production_monthly --mart fct_frac_job --mart fct_frac_stage --mart dim_document --mart document_chunk
~~~

The local replay uses fixture identifiers R0001 through R0003. R0001 is permanently excluded from serving. The sealed R0002 failed its protected evaluation. Neither the fixtures nor a passing DEV build grant release eligibility.

~~~powershell
& $py -X utf8 -m ai.evals.evaluate ../oilgas_output/state/v3_final.duckdb
& $py -X utf8 -m ai.evals.lab
& $py -X utf8 -m ai.evals.integration
& $py -X utf8 -m ai.evals.replay
& $py -X utf8 -m ai.evals.cutover
~~~

For a **fresh** workspace after the original pipeline validation, create the isolated default and release databases below. The lab refuses a pre-existing database. Run only once per clean workspace. The replay builder intentionally refuses registered release IDs. Do not reuse these synthetic review records for any live release.

~~~powershell
& $py -X utf8 -m ai.knowledge.lab
Push-Location dbt
$env:DBT_TARGET_PATH = 'target/v3_final'
$env:OILGAS_LOCAL_DB = '../../oilgas_output/state/v3_final.duckdb'
& $dbt build --target local
$env:DBT_TARGET_PATH = 'target/v3_evidence'
$env:OILGAS_LOCAL_DB = '../../oilgas_output/state/v3_evidence.duckdb'
& $dbt build --target local --vars '{release_id: R0001, enable_corpus: true, as_of: "2026-12-14"}'
Pop-Location
Remove-Item Env:DBT_TARGET_PATH, Env:OILGAS_LOCAL_DB
& $py -X utf8 -m ai.evals.replay --build
~~~

Run these in a dedicated shell. Diagnostic artifacts live under dbt/target and logs, and databases and snapshots under oilgas_output. Their identities and non-sensitive measurements are in the test report (retained locally).

## Generate a local preview

From the pipeline folder, set the digest to a locally registered snapshot filename without the extension. Use a new output directory per attempt. Mode manual and sql render the same view DDL. Mode dbt emits dbt arguments and leaves view ownership with dbt. Add --corpus with a 64-character reviewed corpus digest to render the expanded dbt package. The local lab corpus is suitable only for previews.

~~~powershell
$source = '5502a2defabed9d68a15cb2017cdaa6a51bbb60a8ae47f7b4e1e4108a1b0ad22'
& $py -X utf8 -m ai.release.package R0100 $source 2026-12-14 --mode manual
~~~

The output is under reports/DEV/R0100/manual. The manifest marks an uncommitted build PREVIEW. A real candidate requires a clean exact checkout, matching source bytes, main ancestry, an approved frozen input and separately assigned authority. Never run generated SQL under the metadata account role. The workflow stops before validation and promotion.

## Extend

- Create a semantic view by adding a dbt semantic SQL file tagged with a new logical ID, a tested physical key, independent reference query and negative case. Update the registry and test the changed view count. Compare the exported Studio DDL and Analyst SQL in the sandbox before authorizing use.
- Create a specialist through agents/registry.yaml. Define a narrow purpose, sample question, view IDs, search scopes, skill names and custom tool IDs. Extend the explicit planner allowlist only after reviewing caller rights and negative tests. The renderer assigns unique names for inherited tools.
- Add permitted text or PDF content through knowledge/catalog.py. Validate license, scope and revision. Use register, parse, proposals and decide separately. The laboratory review is a fixture. A human must inspect actual spans and approve documents separately from changes to rules or ontology. Add reviewed terms to dbt/seeds/ontology and change metrics only in dbt. No automatic publication.
- Add cases once to evals/cases.jsonl. Reference IDs in suites.yaml. Keep holdout separate. Require supported labels for citations and independent reference SQL for numerical decisions. A missing observation or assertion cannot pass.
