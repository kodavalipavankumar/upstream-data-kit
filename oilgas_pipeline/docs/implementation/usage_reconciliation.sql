-- Run under the restricted cost reader in a reserved trial window.
-- Use a UTC session and retain query IDs and extraction times with every result.
SHOW RESOURCE MONITORS LIKE 'OILGAS_V3_LIMIT';
SHOW WAREHOUSES LIKE 'OILGAS%';
SHOW CORTEX SEARCH SERVICES IN ACCOUNT;

SELECT CURRENT_TIMESTAMP() AS observed_at, date, currency, free_usage_balance, capacity_balance,
       on_demand_consumption_balance
FROM snowflake.organization_usage.remaining_balance_daily
WHERE date >= '2026-12-13'
ORDER BY date DESC;

SELECT usage_date, service_type, sum(credits_used_compute) AS compute,
       sum(credits_used_cloud_services) AS cloud,
       sum(credits_adjustment_cloud_services) AS adjustment, sum(credits_billed) AS billed
FROM snowflake.account_usage.metering_daily_history
WHERE usage_date >= '2026-12-13'
GROUP BY usage_date, service_type ORDER BY 1,2;

SELECT warehouse_name, min(start_time), max(end_time), sum(credits_used_compute) AS compute
FROM snowflake.account_usage.warehouse_metering_history
WHERE start_time >= '2026-12-13' AND warehouse_name IN
 ('OILGAS_DEV_QUERY_WH','OILGAS_DEV_INDEX_WH','OILGAS_PROD_QUERY_WH','OILGAS_PROD_INDEX_WH')
GROUP BY warehouse_name;

-- Diagnostic subledgers. Never sum them again into the account totals.
SELECT start_time, end_time, request_id, parent_request_id, agent_database_name, agent_schema_name,
       agent_name, token_credits, tokens, thread_id, metadata:role_name::string as role_name,
       metadata:sql_query_credits::number(38,12) as sql_credits,
       metadata:ai_functions_credits::number(38,12) as function_credits,
       tokens_granular, credits_granular
FROM snowflake.account_usage.cortex_agent_usage_history
WHERE start_time >= '2026-12-13' AND agent_database_name IN ('OILGAS_GOLD_DEV','OILGAS_GOLD_PROD')
ORDER BY 1,2;

SELECT start_time, request_count, credits
FROM snowflake.account_usage.cortex_analyst_usage_history
WHERE start_time >= '2026-12-13' ORDER BY 1;

SELECT query_id, start_time, role_name, warehouse_name, query_tag, execution_status
FROM snowflake.account_usage.query_history
WHERE start_time >= '2026-12-13' AND (startswith(role_name,'OILGAS_') OR startswith(query_tag,'OILGAS_'))
ORDER BY start_time, query_id;

-- Keep the native hourly grain. Do not join these arrays or add these diagnostic costs to billed totals.
SELECT start_time, end_time, query_id, warehouse_id, role_names[0]::string AS principal_role,
       model_name, function_name, credits, metrics
FROM snowflake.account_usage.cortex_ai_functions_usage_history
WHERE start_time >= '2026-12-13' AND startswith(role_names[0]::string,'OILGAS_');

SELECT usage_date,database_name,schema_name,service_name,service_id,consumption_type,credits,model_name,tokens
FROM snowflake.account_usage.cortex_search_daily_usage_history
WHERE usage_date >= '2026-12-13' AND startswith(database_name,'OILGAS_');
