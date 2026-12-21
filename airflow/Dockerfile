FROM astrocrpublic.azurecr.io/runtime:3.4-2
# dbt in an isolated venv (avoids dependency conflicts with Airflow)
RUN python -m venv dbt_venv && dbt_venv/bin/pip install --no-cache-dir dbt-postgres