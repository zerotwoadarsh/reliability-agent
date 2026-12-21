from datetime import datetime

try:
    from airflow.sdk import DAG
except ImportError:
    from airflow import DAG

try:
    from airflow.providers.standard.operators.bash import BashOperator
    from airflow.providers.standard.operators.python import PythonOperator
except ImportError:
    from airflow.operators.bash import BashOperator
    from airflow.operators.python import PythonOperator

from callbacks import notify_failure, notify_success, request_briefing
from dbt_common import DBT_ENV, dbt

with DAG(
    dag_id="sport24_monthly",
    description="Monthly load: check source, load, build, then ask the agent for the data-load briefing",
    start_date=datetime(2026, 1, 1),
    schedule=None,                     # triggered manually for the demo
    catchup=False,
    default_args={"retries": 0, "on_failure_callback": notify_failure},
    tags=["sport24", "monthly"],
) as dag:

    # Scenario 4: `touch airflow/include/source_delayed.flag` simulates a late upstream file; delete it to "deliver" it.
    check_source_ready = BashOperator(
        task_id="check_source_ready",
        bash_command=(
            'if [ -f /usr/local/airflow/include/source_delayed.flag ]; then '
            'echo "ERROR: expected source file sport24_monthly_export.csv not found; '
            'upstream delivery has not arrived yet"; exit 1; fi; '
            'echo "source file present"'
        ),
    )

    load_source_data = BashOperator(
        task_id="load_source_data",
        bash_command=dbt("seed"),
        env=DBT_ENV,
        append_env=True,
    )

    dbt_build = BashOperator(
        task_id="dbt_build",
        bash_command=dbt('build --exclude "resource_type:seed"'),
        env=DBT_ENV,
        append_env=True,
    )

    # Fire-and-forget: a briefing problem must never fail the pipeline
    post_load_briefing = PythonOperator(task_id="post_load_briefing", python_callable=request_briefing)

    notify_ok = PythonOperator(task_id="notify_success", python_callable=notify_success)

    check_source_ready >> load_source_data >> dbt_build >> post_load_briefing >> notify_ok