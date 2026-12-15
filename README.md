# Upstream Snowflake lab

Private personal source distribution. This repository includes the public-data parser, dbt models, agent definitions, offline fixtures, release tooling and restricted workflow templates. Source documents, account inventories, local proposals, raw rows and credentials are excluded.

Use Python 3.12 and install oilgas_pipeline/requirements.txt. From oilgas_pipeline/dbt run dbt deps --target local. Then run python -m unittest discover -s tests and python -m ai.ci.check from oilgas_pipeline. See [the operator guide](oilgas_pipeline/ai/README.md) for full-data prerequisites. Generated previews and test identities have no serving authority. The loader is frozen by default. Only the five registered public sources carry the public_source_only flag.
