-- Run under the restricted cost reader in a reserved trial window.
-- Keep a private {query, observed_at, rows} receipt per query. Re-read overlapping
-- UTC days as usage posts. Reconcile after the documented reporting delays,
-- including SQL attribution (up to 8 hours) and balance (up to 72 hours).
-- Set the UTC start and exclusive end here or bind the desired replay window.
ALTER SESSION SET TIMEZONE='UTC';
SET meter_start = DATEADD(day,-4,CURRENT_DATE());
SET meter_end = DATEADD(day,1,CURRENT_DATE());
SHOW RESOURCE MONITORS LIKE 'OILGAS_V3_LIMIT';
SHOW WAREHOUSES LIKE 'OILGAS%';
SHOW CORTEX SEARCH SERVICES IN ACCOUNT;

SELECT CURRENT_TIMESTAMP() AS observed_at, date, currency, free_usage_balance, capacity_balance,
       on_demand_consumption_balance
FROM snowflake.organization_usage.remaining_balance_daily
WHERE date >= $meter_start AND date < $meter_end
ORDER BY date DESC;

SELECT usage_date, service_type, sum(credits_used_compute) AS compute,
       sum(credits_used_cloud_services) AS cloud,
       sum(credits_adjustment_cloud_services) AS adjustment, sum(credits_billed) AS billed
FROM snowflake.account_usage.metering_daily_history
WHERE usage_date >= $meter_start AND usage_date < $meter_end
GROUP BY usage_date, service_type ORDER BY 1,2;

SELECT date, currency, UPPER(rating_type) AS rating_type, service_type, effective_rate
FROM snowflake.organization_usage.rate_sheet_daily
WHERE date >= $meter_start AND date < $meter_end AND account_locator = CURRENT_ACCOUNT()
  AND UPPER(billing_type) = 'CONSUMPTION';

-- Posted charges include storage and serverless services. Keep the funding
-- source, rebates and corrections separate. Do not multiply by a list price.
SELECT usage_date, service_type, currency, balance_source, billing_type,
       SUM(usage_in_currency) AS usage_in_currency
FROM snowflake.organization_usage.usage_in_currency_daily
WHERE usage_date >= $meter_start AND usage_date < $meter_end AND account_locator = CURRENT_ACCOUNT()
GROUP BY usage_date, service_type, currency, balance_source, billing_type;

SELECT usage_date, storage_bytes, stage_bytes, failsafe_bytes
FROM snowflake.account_usage.storage_usage
WHERE usage_date >= $meter_start AND usage_date < $meter_end;

SELECT warehouse_name, start_time, end_time, credits_used_compute AS compute
FROM snowflake.account_usage.warehouse_metering_history
WHERE start_time >= $meter_start AND start_time < $meter_end AND warehouse_name IN
 ('OILGAS_DEV_QUERY_WH','OILGAS_DEV_INDEX_WH','OILGAS_PROD_QUERY_WH','OILGAS_PROD_INDEX_WH')
ORDER BY warehouse_name, start_time;

-- CoWork is a distinct invoice category. The following Agent view excludes it.
-- Diagnostic subledgers. Never sum them again into the account totals.
SELECT start_time, end_time, request_id, parent_request_id, agent_database_name, agent_schema_name,
       agent_name, token_credits, tokens, thread_id, metadata:role_name::string as role_name,
       metadata:sql_query_credits::number(38,12) as sql_credits,
       metadata:ai_functions_credits::number(38,12) as function_credits,
       tokens_granular, credits_granular
FROM snowflake.account_usage.cortex_agent_usage_history
WHERE start_time >= $meter_start AND start_time < $meter_end AND agent_database_name IN ('OILGAS_GOLD_DEV','OILGAS_GOLD_PROD')
ORDER BY 1,2;

SELECT start_time, request_count, credits
FROM snowflake.account_usage.cortex_analyst_usage_history
WHERE start_time >= $meter_start AND start_time < $meter_end ORDER BY 1;

SELECT query_id, start_time, end_time, role_name, warehouse_name, SHA2(query_tag) AS tag_hash,
       SHA2(TO_JSON(TO_VARIANT(user_name))) AS principal, SHA2(query_text) AS sql_hash,
       execution_status, total_elapsed_time, error_code
FROM snowflake.account_usage.query_history
WHERE start_time >= $meter_start AND start_time < $meter_end AND (startswith(role_name,'OILGAS_') OR startswith(query_tag,'OILGAS_'))
ORDER BY start_time, query_id;

-- Separate diagnostic for warehouse compute per actual query, excluding idle time.
-- Keep the attribution ID and times. Missing usage here is not evidence of zero cost.
SELECT a.query_id, a.start_time, a.end_time, a.credits_attributed_compute, a.credits_used_query_acceleration
FROM snowflake.account_usage.query_attribution_history a
JOIN snowflake.account_usage.query_history h ON h.query_id = a.query_id
WHERE a.start_time >= $meter_start AND a.start_time < $meter_end
  AND (startswith(h.role_name,'OILGAS_') OR startswith(h.query_tag,'OILGAS_'));

-- Keep the native hourly grain. Do not join these arrays or add these diagnostic costs to billed totals.
SELECT start_time, end_time, query_id, warehouse_id, role_names[0]::string AS principal_role,
       model_name, function_name, credits, metrics
FROM snowflake.account_usage.cortex_ai_functions_usage_history
WHERE start_time >= $meter_start AND start_time < $meter_end AND startswith(role_names[0]::string,'OILGAS_');

SELECT usage_date,database_name,schema_name,service_name,service_id,consumption_type,credits,model_name,tokens
FROM snowflake.account_usage.cortex_search_daily_usage_history
WHERE usage_date >= $meter_start AND usage_date < $meter_end AND startswith(database_name,'OILGAS_');
