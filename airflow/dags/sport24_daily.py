from datetime import datetime

try:                                   # Airflow 3
    from airflow.sdk import DAG
except ImportError:                    # Airflow 2
    from airflow import DAG

try:
    from airflow.providers.standard.operators.bash import BashOperator
    from airflow.providers.standard.operators.python import PythonOperator
except ImportError:
    from airflow.operators.bash import BashOperator
    from airflow.operators.python import PythonOperator

from callbacks import notify_failure, notify_success
from dbt_common import DBT_ENV, dbt

with DAG(
    dag_id="sport24_daily",
    description="Nightly: load source data, then dbt build (models + tests)",
    start_date=datetime(2026, 1, 1),
    schedule="0 2 * * *",
    catchup=False,
    default_args={"retries": 0, "on_failure_callback": notify_failure},   # fail fast; tell the agent
    tags=["sport24", "dbt"],
) as dag:

    load_source_data = BashOperator(
        task_id="load_source_data",
        bash_command=dbt("seed"),      # stands in for the real upstream load
        env=DBT_ENV,
        append_env=True,
    )

    dbt_build = BashOperator(
        task_id="dbt_build",
        bash_command=dbt('build --exclude "resource_type:seed"'),
        env=DBT_ENV,
        append_env=True,
    )

    # Runs only when everything upstream succeeded -> triggers the automatic all-clear
    notify_ok = PythonOperator(task_id="notify_success", python_callable=notify_success)

    load_source_data >> dbt_build >> notify_ok