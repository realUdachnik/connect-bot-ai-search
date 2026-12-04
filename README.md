# Connect Bot — Production Hybrid Search & LLM Telegram Bot

Production-grade Telegram bot & local web UI for searching verified founder, investor, and executive contacts across a structured Telegram channel archive (`@kirillfomichev_connectbot`).

## Architecture Highlights

- **Hybrid Retrieval & Query Routing** (`query_router_v2.py`, `lean_retrieval.py`, `source_search.py`, `declared_expertise.py`): combines structured metadata filtering, exact entity/expertise matching, and semantic/hybrid retrieval over indexed channel posts.
- **Grounded LLM Synthesis & Fact Verification** (`answer_v2.py`, `facts_v2.py`, `scope_guard.py`, `paid.py`): OpenRouter LLM integration with strict source-link grounding, scope validation, response caching, bounded spend guards, and zero automatic paid retries.
- **Production Telegram Adapter & Admin Panel** (`telegram_adapter.py`, `telegram_format.py`, `bot_admin.py`, `broadcasts.py`, `analytics.py`, `feedback_flow.py`): resilient polling, typing indicators, allowlist/public access control, daily quotas, broadcast scheduling, feedback collection, and usage analytics stored in SQLite.
- **Security & Hardening** (`service_entry.py`, `run_connect.py`): designed to run as an unprivileged `systemd` service with `LoadCredential`, `umask 0o077`, strict data-only `.env` parsing (no shell execution), and full regression test suites.

## Quick Start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Fill in OPENROUTER_API_KEY and CONNECT_TELEGRAM_TOKEN (chmod 600 .env)

# Run Telegram bot
python3 run_connect.py telegram --env-file .env

# Or run local web UI
python3 run_connect.py web --port 8787
```

## Testing

```bash
PYTHONPATH=. python3 -m unittest discover -s tests -p "test_*.py"
```

## Disclaimer

This public repository contains only the sanitized source code and automated tests. All API keys, bot tokens, runtime SQLite databases, and private channel archives are intentionally excluded.
