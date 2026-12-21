"""Which dashboards (and which people) are affected when a DAG or model fails."""
import yaml

from agent.core.config import ROOT

_PATH = ROOT / "agent" / "impact_map.yml"


def load() -> dict:
    return yaml.safe_load(_PATH.read_text())


def impact_for(dag_id: str | None = None, models: list[str] | None = None) -> list[dict]:
    cfg = load()
    names: list[str] = []
    if dag_id:
        names += cfg["dags"].get(dag_id, {}).get("dashboards", [])
    for m in models or []:
        names += cfg["models"].get(m, [])
    seen, result = set(), []
    for n in names:
        if n not in seen and n in cfg["dashboards"]:
            seen.add(n)
            result.append({"dashboard": n, **cfg["dashboards"][n]})
    return result