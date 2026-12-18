# Reliability Agent Demo

One agent that **prevents, detects and resolves** data pipeline problems (synthetic Sport24-style inflight viewership data).

## Phase 0: setup
1. `python -m venv .venv` and activate it, then `pip install -r requirements.txt`
2. `cp .env.example .env` and fill in the keys
3. Run the smoke tests in `smoke_tests/` in order (see `smoke_tests/README.md`)

Synthetic data only. Never commit `.env`.
# reliability-agent
