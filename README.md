# Upstream data kit for Snowflake

**Acceptance is on hold.** This is a private source distribution for a personal Snowflake trial. The last experimental graphs are retained and the production route is closed. No CI result authorizes serving. The [operating procedures](oilgas_pipeline/docs/runbooks/OPERATIONS.md) describe prerequisites, active and isolated service contracts, qualification, promotion and recovery.
 This repository includes the public-data parser, dbt models, agent definitions, offline fixtures, release tooling and restricted workflow templates. Source documents, account inventories, local proposals, raw rows and credentials are excluded.

Use Python 3.12 and run `python -m pip install --require-hashes -r oilgas_pipeline/requirements.lock` in a new virtual environment. Direct requirements live in `requirements.txt`. From oilgas_pipeline/dbt run dbt deps --target local. Then run python -m unittest discover -s tests and python -m ai.ci.check from oilgas_pipeline. See [the operator guide](oilgas_pipeline/ai/README.md) for full-data prerequisites. Generated previews and test identities have no serving authority. The loader is frozen by default. Only the five registered public sources carry the public_source_only flag.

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

## Protected release checks

From `oilgas_pipeline`, run `python -m ops.acceptance --output reports/dispatch` to generate the redacted static reachability report, frozen assignment files and machine-readable execution checklist. The [release worker guide](oilgas_pipeline/docs/runbooks/RELEASE_WORKERS.md) covers identity separation, deployment, recovery and rollback. The [OpenAPI contract](oilgas_pipeline/ai/control_plane/api.yaml) describes caller authentication and response fields. Use `python -m ops.lifecycle promote --check` only with the protected worker's approved campaign. It checks the next step without advancing the release.

## Runtime entry points

Run commands from `oilgas_pipeline`. `python -m ops.portal --help` describes the authenticated service. `python -m ops.allowance status` reads the independently signed funding policy and the shared reservation journal. `python -m ops.lifecycle promote --check` reports the next independently authorized step. All three require protected configuration for operation. No secret, production grant, source document or protected case file is distributed with this repository.

## Replacement releases

R0007 and R0008 are isolated experimental candidates. The public-data inputs, seven reviewed revisions, eleven bindings, 18 semantic views and native skills travel with each graph. R0001 through R0008 remain ineligible for serving and rollback. The protected route stays closed pending independent evaluation.

See the [architecture](oilgas_pipeline/docs/architecture/SYSTEM_ARCHITECTURE.md) and [operator guide](oilgas_pipeline/docs/runbooks/OPERATIONS.md). With the private receipts present, run `python docs/implementation/verify_replacements.py` from `oilgas_pipeline` to reproduce the delivered graphs from Git. This command makes no Snowflake writes. The private evidence and evaluation catalog are excluded from Git.
