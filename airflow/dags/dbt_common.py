"""Shared helpers for running dbt from Airflow."""
import os

DBT_BIN = "/usr/local/airflow/dbt_venv/bin/dbt"
DBT_DIR = "/usr/local/airflow/include/dbt"

# target/ and logs/ go to /tmp so the mounted folder never hits permission issues
DBT_FLAGS = (
    f"--project-dir {DBT_DIR} --profiles-dir {DBT_DIR} "
    "--target-path /tmp/dbt_target --log-path /tmp/dbt_logs"
)

# dbt_project/profiles.yml reads these; the warehouse is on the host at port 5433
DBT_ENV = {
    "PG_HOST": os.getenv("PG_HOST", "host.docker.internal"),
    "PG_PORT": os.getenv("PG_PORT", "5433"),
    "PG_DB": os.getenv("PG_DB", "sport24"),
    "PG_USER": os.getenv("PG_USER", "dbt_user"),
    "PG_PASSWORD": os.getenv("PG_PASSWORD", "dbt_password"),
}


def dbt(command: str) -> str:
    return f"{DBT_BIN} {command} {DBT_FLAGS}"