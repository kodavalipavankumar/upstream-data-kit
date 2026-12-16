# Implemented architecture

## Working local path

~~~text
Raw files -> existing parser and SQLite state -> Parquet and document copies
                                              -> byte checks and snapshot JSON
Parquet -> DuckDB Silver views -> Gold tables -> grain-specific SQL metric checks
                              -> disclosure / monitored-well bridge -> proxy with status
Document text + local review rows -> scoped projections -> original hash and page check
Synthetic references -> revision catalog -> reviewed test chunks -> release corpus
Ontology seeds -> glossary and typed resolver -> approved Analyst request construction
Retained tables + rendered specs -> local registry drill -> smoke, recovery and revocation
~~~

Bronze has 66 parser outputs. The derived baseline has 22 Silver and 24 Gold models. Three additional coverage and bridge models and a glossary build by default. The optional corpus adds five models. Semantic DDL is enabled only on Snowflake. DEV and PROD dbt parsing produces 18 definitions. The runner checks the 380 existing Gold column names and types through contracts inferred from the two engines. Precision, permissions and runtime equivalence must be retested on the deployment account.

The bridge separately aggregates monitored stages. It requires one compatible disclosure, one LAS API prefix, string-preserving identity, nonnegative gallons, a contiguous stage map and a job window containing all UTC stage dates. Date-only disclosures cannot prove lateral treatment identity. Unmatched, ambiguous, disjoint and incomplete maps keep a reason and a null ratio. The proxy is not eligible for a claim of unusually high usage without an independently reviewed cohort. The peer helper returns a descriptive count only.

## Runtime components and evidence limits

~~~text
Registry + shared skills + policy + tool contracts -> generated release-local agent specs
  master -> six independent specialists by FQN
  DEV flat -> explicit tool union
  DEV toolset -> inherited tool definitions
  explicit client -> allowlisted parallel calls -> validated evidence -> reconciliation
                 -> reviewed packet -> direct Analyst request
                 -> report keys -> exact scoped evidence
~~~

Trial runs exercised native routing, flat and inherited tool selection in release-specific namespaces. A successful outer route can hide a suspended child warehouse. Check the returned rows independently. The explicit orchestrator accepts async call and independent observed-result adapters. Local tests supply these adapters. The REST transport binds version-qualified names and asks for a complete JSON response. The trial replay checks typed output for a small case set. Complete nested SQL identity and role validation remain open. Never treat model prose as a verified record. Direct Analyst requests do not execute generated SQL. The master has no index attached. A synthetic glossary verdict has no authority over an existing calculation.

Search owners can expose indexed material. Operational, completions and reference projections each require separate grants. The local resolver does not substitute for Snowflake authorization. Existing raw text is reused to preserve per-document identity. The retrieval path checks approved hashes, matching report, well, date and page. Legacy incremental chunks remain available in the baseline only. Release tables rebuild with suppressed legacy URLs. The document link tool requires an independently provisioned, hash-addressed ORIGINALS stage and caller permissions. No presigned links are generated.

## Deployment paths

~~~text
Reviewed clean Git checkout -> original hashes -> pinned Git stage copy and readback
                            -> renderer -> package digests and dependency inventory
PR -> credential-free checks
DEV dispatch -> restricted identity -> Native Git readback -> dbt -> full AI candidate
Sealed inventory + protected harness -> validation -> trusted cutover  [live work pending]
~~~

SQL owns Search. dbt owns derived models, seeds and semantic views. SQL-only experiments render views from the same dbt sources into separate lab namespaces. A local bundle includes source and rendered hashes, agent references, tool and Search bindings. inventory.py resolves executed dbt dependencies and tests from matching invocation IDs. The first complete PROD graph was sealed and independently read back. It failed protected evaluation. The local registry has a durable pending record, single-writer transaction, prior-pointer condition, version/default checks and fail-closed revocation. The Snowflake controller also ran in a separate drill schema against synthetic endpoints. The protected consumer view is empty. Clean DEV contains six specialists, the router and two comparison topologies. The sealed PROD graph contains the six specialists and the router.

Use the root specification for the target diagrams. Text flows here show implemented boundaries. The Mermaid CLI was unavailable.

## Execution boundaries and observed capabilities

| Capability | Implementation and evidence | Boundary |
|---|---|---|
| Native delegation | [Cortex router](https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-agents-router) and separate flat and toolset comparison agents | A single child route does not establish parallel execution. Child tools require independent message and SQL evidence. |
| Application planning | [Structured AI_COMPLETE](https://docs.snowflake.com/en/sql-reference/functions/ai_complete-structured-outputs) returns a bounded plan. A schema, caller grants, typed output contracts and acyclic dependencies constrain execution. Parallel B2H and dependent Volve investigations ran in DEV. | Only verified measurements and quotations can be reported. The DEV incident adapter reads the original page. PROD requires a current authorization and revocation check. |
| Cross-domain reasoning | Independent SQL from the filing and stage specialists is matched to warehouse history, fresh physical-table references and a second identity lookup. | A calendar overlap cannot attribute individual pumped volumes. An unmatched filing stops the ratio. |
| Knowledge | Reviewed glossary and field bindings, scoped Search, exact report identifiers, original hashes, PDF pages and normalized text line ranges | The seed ontology and resolver are application code. No native Business Ontology availability is presumed. |
| Integration | Managed MCP in DEV. Separate OAuth Worker serves synthetic tools. | External tool responses have no measurement authority. Recheck discovery, scope, authorization and revocation on every contract change. |
| Delivery | Isolated dbt build with 18 semantic views and staged original readback. Nine version pins in clean DEV. | SQL and manual comparison paths still cover a subset. The Azure templates require verification on an actual Server installation. |
| Recovery | Protected route checks a sealed graph, independent validation, policy, snapshot and revocations. Live denials preserved an empty route. | Successful promotion and rollback require two eligible graphs. The SQLite drill has no Snowflake serving effect. |

The caller supplies identity, immutable release and approved scope. A specialist cannot extend that scope. Each call gets its own restricted connection and query tag. A failed tool, non-finite total, duplicate query, missing citation or changed pin invalidates that claim. Inspect per-call timings and plan, tool, SQL, history, reference and source digests in the private receipt. The application returns partial results explicitly. The compare path keeps incompatible units and windows separate.

## Release-bound delivery and validation

The protected consumer first resolves the secure route, binds the caller and selected definition, and rechecks access before publishing a result. The native master routes to six specialists. DEV adds flat and inherited-tool variants for comparison. The explicit investigation engine can dispatch independently traced children. Tool inheritance alone provides no proof of specialist reasoning.

The discovery planner selects typed, authorized measurement or investigation scopes. Unsupported combinations require clarification or denial. It cannot introduce a join, authorize a source or change a unit. The original explicit contracts remain available. Evidence from discovery alone establishes neither successful child execution nor generalization.

The reviewed glossary and relational bindings provide the deterministic fallback. Native skill content is delivered through an owner-controlled named stage. A draft export conveys no approval to import new terms or enable automatic knowledge refresh. The managed MCP lab object and the independent OAuth service have separate authorization boundaries.

The full dbt build, source archive, exact stage copies and dependency graph are bound to the same candidate. The builder loses release-scoped rights at handoff. A separate validator compares table fingerprints, document revisions, semantic results and native agent defaults. Delivery and readback confer no right to serve. The original critical set and an independent signed blind supplement must both satisfy the release policy. Both historical failed releases are excluded by the secure eligibility view.
