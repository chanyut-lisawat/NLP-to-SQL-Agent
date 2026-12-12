# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Thai NL-to-SQL microservice (FastAPI + LangChain). It takes a Thai question and returns SQL, result rows, column metadata, a result summary and a chart recommendation. The caller (a "Consumer", e.g. the STS backend) does its own rendering. User-facing docs and the README are mostly in Thai.

## Commands

Dependencies are managed with `uv` (`uv sync`; `./setup.sh` does the first-time setup). CI installs from `requirements.txt` on Python 3.11.

```bash
# Tests: bare pytest collects only tests/ (scripts/ is excluded on purpose)
uv run pytest
uv run pytest tests/unit/test_sql_safety.py
uv run pytest tests/unit/test_agent_loop.py -k "followup"

# Lint (the CI gate). Only rules E4/E7/E9/F; scripts/ and examples/ are excluded.
# ruff is not in the venv; run CI's pinned version through uvx
uvx ruff@0.17.3 check .

# Dev server on :8000 with auto-reload of api/ and core/. Uses .env (frees port 8000 from the launchd service)
./start_server.sh
# Standalone demo on 127.0.0.1:8001: forces APP_MODE=demo, SQLite local_database.db, profile "demo"
./start_demo.sh

# STS evaluation (needs DATABASE_URL to the STS datasource and an LLM key)
python eval/run_eval_sts.py --model openai/gpt-4o-mini --engine agent --limit 5
python eval/sweep_sts.py   # edit MODELS / ABLATION inside the file first
```

Tests must not call a real LLM or database. CI sets `MODEL_PROVIDER=ollama` and mocks the rest. Tests that import the app set `os.environ` (for example `API_KEY` and `DATABASE_URL=""`) **before** importing `core.config` / `api.main`, which is why E402 is ignored.

## Architecture

**Request path.** `api/main.py` `create_app()` mounts `api/routes.py` under `/api`. The routes are guarded by `require_api_key` when a key is enforced. `api/dependencies.py` holds process-wide state in `GlobalStateManager`: the one read-only SQLAlchemy engine plus a singleton `NLPEngine`. On startup the app warms the engine (schema cache and RAG indexes) and runs a periodic re-warm loop.

**Two answer paths behind `POST /api/query`**, chosen by whether the `history` field is present (ADR 0006):
- `history` omitted or null: the legacy one-shot pipeline `NLPEngine.query_database()` in `core/services/engine.py`. It builds the prompt from the schema and RAG examples, makes one LLM call, then `validate_and_sanitize_sql`, executes, and retries with self-correction up to `MAX_RETRIES`.
- `history` present (even `[]`): the conversational agent `run_agent_turn()` in `core/services/agent.py`. This is a function-calling loop with tools (`get_schema`, `describe_table`, `sample_values`, `plan`, `run_sql`, `final_answer`) plus mechanical guards: follow-up shape checks and grounding of the Thai message and the Analysis in the Turn's own rows (ADR 0010). It answers with a Result, a Clarification or a Refusal. `/api/query/stream` returns the same thing with Progress events. Sessions are stateless: the Consumer resends the history on every call.

Both paths share `NLPEngine._prepare_context()`, which runs example RAG (`core/data/rag_store.py`, Chroma in `rag_db/`) and schema RAG/pruning (`core/data/schema_rag.py` + `core/domain/schema_pruning.py`, Chroma in `schema_rag_db/`, `SCHEMA_STRATEGY=pruned|full`). The schema denylist hides backup, audit, token and PII tables from the prompt. Response shaping is deterministic, never LLM-based: `core/viz/column_meta.py` builds the column metadata and summary (ADR 0004), and `core/viz/viz_recommender.py` picks the chart kind and axes (ADR 0008, ADR 0015; it uses an LLM only if `ENABLE_INTELLIGENT_VIZ`).

**SQL safety** (`core/domain/sql_safety.py`): parses with sqlglot and allows reads only. It forces a plain-integer LIMIT (`MAX_SQL_LIMIT`, default 500; `LIMIT ALL`, subqueries and `FETCH` are replaced) and rejects dangerous functions (`pg_sleep*`, `set_config`, …) and tables from other schemas, then checks tables against the allowlist. At execution time, `core/data/database.py` adds two more guards: `create_readonly_engine` re-applies `SQL_TIMEOUT_SECONDS` on every pool checkout, and `run_select` never reads more than the row cap. Execute SQL through `run_select`, not `pd.read_sql`. Personal-data columns (`column_blocked()` in `core/services/data_knowledge.py`, widened per profile) may not appear in any SELECT list except under `COUNT`. Pass `**pii_guard(...)` to `validate_and_sanitize_sql` on every path that runs model SQL (ADR 0016). The DB role is also read-only (ADR 0001). The dialect always comes from the datasource engine, not from the client.

**Domain profiles** (`profiles/<name>/`, loaded by `core/profiles.py`, chosen by `DOMAIN_PROFILE`) are where datasource-specific knowledge lives. Each has `hints.md`, `examples.json` (few-shot RAG corpus), `schema_mappings.json` and `table_notes.json`. `sts` is the production profile, `demo` is the SQLite sample and `receipt_sample` is legacy. Support for a new database is added as a new profile plus an evaluation, not as runtime switching (ADR 0011). Examples sync into Chroma only at startup, so restart after editing a profile.

**Deployment modes** (`APP_MODE`, validated in `core/config.py`):
- `service`: Consumer-only and requires `API_KEY`.
- `demo`: mounts `web/` at `/`, leaves `/api` unauthenticated and requires an empty key.
- `auto`: picks between the two based on `API_KEY`.

Only demo mode mounts `api/demo_routes.py` (`/api/demo/connect` for runtime datasource switching, ADR 0013, and the profile wizard `/api/demo/profile/*`, which writes through `core/profile_writer.py`, ADR 0014). Never let these leak into service mode (ADR 0012).

**Demo UI** (`web/`): plain ES modules with no build step. Charts use ECharts (ADR 0015).

**Eval** (`eval/`): the benchmark is `eval/benchmark_sts.json`. Questions are scored by result-set equivalence against the gold SQL (`eval/scoring.py`) and broken down by source_tag and category (ADR 0007). `--engine pipeline|agent` selects the answer path. Result JSONs and write-ups live in `eval/sts/`.

## Conventions

- Use the vocabulary in `CONTEXT.md` (Consumer, Datasource, Domain profile, Turn, Answer, Result, Clarification, Refusal, Entity label, Analysis, …). Read the relevant ADRs in `docs/adr/` before changing an area, and say so explicitly if a change contradicts one.
- The `/api/query` response envelope is a contract with Consumers (ADR 0003). Changes must be additive.
- Never return `str(exception)` to a caller. Pass it through `public_message(code, detail, request_id)` in `api/errors.py`, which logs the detail and returns a fixed Thai message outside the demo UI.
- Git commits: do not add a `Co-Authored-By: Claude …` trailer (or any Claude attribution line) to commit messages. Follow the existing Conventional Commits style (`docs: …`, `fix(web): …`).

## Agent skills

### Issue tracker

GitHub Issues on `chanyut12/NLP-to-SQL-Agent`, via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Defaults used as-is (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `CONTEXT.md` + `docs/adr/` at the repo root. See `docs/agents/domain.md`.
