# Upstream Snowflake lab

Private personal source distribution. This repository includes the public-data parser, dbt models, agent definitions, offline fixtures, release tooling and restricted workflow templates. Source documents, account inventories, local proposals, raw rows and credentials are excluded.

Use Python 3.12 and install oilgas_pipeline/requirements.txt. From oilgas_pipeline/dbt run dbt deps --target local. Then run python -m unittest discover -s tests and python -m ai.ci.check from oilgas_pipeline. See [the operator guide](oilgas_pipeline/ai/README.md) for full-data prerequisites. Generated previews and test identities have no serving authority. The loader is frozen by default. Only the five registered public sources carry the public_source_only flag.

## Working from the repository root

Use Git directly in this folder. The pipeline, download utilities, workflow definitions and deployment templates share one history. Local plans, private reports, datasets, credentials and build directories stay outside the source distribution.

Run the following commands from the root after installing the dependencies.

~~~sh
git status -sb
cd oilgas_pipeline
python -m ops.export --index --history
python -m ai.ci.check
python -m unittest discover -s tests
~~~

The source ZIP command, `python make_zips.py codebase`, packages the checked Git index, including staged changes. The separate samples command reads local data. Keep sample archives private.

The shared evaluation catalog omits protected questions. To replay protected evidence, point `OILGAS_VALIDATION_CATALOG` to the original full JSONL file outside the checkout. The loader checks its frozen digest. Historical audits in `oilgas_pipeline/docs/implementation` require the corresponding local plans, receipts and original source snapshots. They do not grant release approval.

## Replacement releases

R0007 and R0008 are isolated experimental candidates. The public-data inputs, seven reviewed revisions, eleven bindings, 18 semantic views and native skills travel with each graph. R0001 and R0002 remain ineligible. The protected route stays closed pending independent evaluation.

See the [architecture](oilgas_pipeline/docs/architecture/SYSTEM_ARCHITECTURE.md) and [operator guide](oilgas_pipeline/docs/runbooks/OPERATIONS.md). With the private receipts present, run `python docs/implementation/verify_replacements.py` from `oilgas_pipeline` to reproduce the delivered graphs from Git. This command makes no Snowflake writes. The private evidence and evaluation catalog are excluded from Git.
