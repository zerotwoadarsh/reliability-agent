CREATE ROLE agent_ro LOGIN PASSWORD 'agent_ro_password';
GRANT CONNECT ON DATABASE sport24 TO agent_ro;
GRANT USAGE ON SCHEMA public TO agent_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO agent_ro;

-- dbt drops and recreates tables on every build, so cover future objects too
ALTER DEFAULT PRIVILEGES FOR ROLE dbt_user IN SCHEMA public GRANT SELECT ON TABLES TO agent_ro;

-- Belt and braces: the database itself refuses writes and runaway queries
ALTER ROLE agent_ro SET default_transaction_read_only = on;
ALTER ROLE agent_ro SET statement_timeout = '15s';