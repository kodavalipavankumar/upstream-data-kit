SELECT TRY_PARSE_JSON(SNOWFLAKE.CORTEX.DATA_AGENT_RUN(
 '{{ fqn }}!{{ version }}',
 $$ {"messages":[{"role":"user","content":[{"type":"text","text":"Which Volve wellbore produced the most oil?"}]}]} $$
));
