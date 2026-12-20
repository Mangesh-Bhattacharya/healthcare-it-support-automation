# Healthcare IT Support Automation

Private AI incident triage for hospital IT: detects outages in RIS/PACS, Oracle, network and EMR systems from logs, redacts patient identifiers, triages with a **self-hosted open-weight LLM**, and files prioritized, SLA-tracked tickets in **Oracle Database**.

[![CI](https://github.com/Mangesh-Bhattacharya/healthcare-it-support-automation/actions/workflows/ci.yml/badge.svg)](https://github.com/Mangesh-Bhattacharya/healthcare-it-support-automation/actions/workflows/ci.yml)
![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)

**Website:** https://mangesh-bhattacharya.github.io/healthcare-it-support-automation/

[![Website screenshot](docs/assets/website-screenshot.png)](https://mangesh-bhattacharya.github.io/healthcare-it-support-automation/)

## What it does

| Step | What happens |
|---|---|
| 1. Detect | Rules flag ORA- errors, PACS/RIS failures, crashes, full disks, memory exhaustion and failed logins, and set a minimum severity |
| 2. Redact | MRNs, health card numbers, DOB, names, phone numbers, emails and HL7 PID segments are replaced before storage or prompting |
| 3. Triage | A local model (Llama 3.1, Mistral, Qwen via Ollama) writes a summary, probable cause and next steps. Guardrails stop prompt injection and prevent severity downgrades; if the model is unavailable, rule playbooks are used |
| 4. Ticket | P1 to P4 ticket in Oracle with an SLA clock and an append-only audit trail; REST API and Streamlit console for staff |

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full design, guardrail order and Oracle hardening.

## Tech stack

| Component | Technology |
|---|---|
| Database | Oracle Database 23ai / 19c (python-oracledb thin mode); SQLite for demos and tests |
| AI | Ollama with open-weight models (default `llama3.1:8b`), JSON mode, Pydantic-validated output |
| API | FastAPI, API-key auth, security headers |
| Console | Streamlit |
| Deployment | Docker Compose (Oracle Free, Ollama, API, console) |
| CI | Ruff, Bandit, pytest with an Oracle 23ai Free service container |

## Quick start

### Demo mode (SQLite, no LLM needed)

```bash
git clone https://github.com/Mangesh-Bhattacharya/healthcare-it-support-automation.git
cd healthcare-it-support-automation
pip install -r requirements-dev.txt
python -m src.ticket_manager                 # creates tickets from the sample log
export HCIT_API_KEY=$(python -c "import secrets;print(secrets.token_urlsafe(32))")
uvicorn --factory src.api:create_app --port 8000
streamlit run dashboard/streamlit_app.py
```

### Full stack (Oracle + local LLM), on a server inside the hospital network

```bash
cp .env.example .env        # set real passwords and API key
docker compose up -d
docker compose exec ollama ollama pull llama3.1:8b
curl -H "X-API-Key: $HCIT_API_KEY" -H "content-type: application/json" \
     -d '{"log_text":"2026-12-18 07:14:45 ERROR ORA-12514: listener down"}' \
     http://localhost:8000/ingest
```

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | DB and LLM status (no auth) |
| POST | `/ingest` | Analyze log text, create tickets |
| GET | `/tickets`, `/tickets/{id}` | List or read tickets |
| PATCH | `/tickets/{id}` | Update status or assignee |
| GET | `/stats`, `/audit` | Metrics and audit trail |

All endpoints except `/health` require the `X-API-Key` header. Interactive docs at `/docs`.

## Testing

```bash
pytest -q                                   # unit tests (SQLite, mocked LLM)
HCIT_ORACLE_PASSWORD=... pytest -q          # also runs the Oracle integration test
```

The suite covers detection rules, PHI redaction, LLM guardrails (hostile, invalid and downgraded model answers), ticket workflow, SLA breaches, API auth and an Oracle round trip. It has been run against Oracle Database 23ai Free and a live `qwen2.5:1.5b` model in Ollama.

## Project structure

```
src/            api.py, log_analyzer.py, phi.py, llm_triage.py, ticket_manager.py, db.py, config.py
sql/            oracle_schema.sql
dashboard/      streamlit_app.py
tests/          pytest suite incl. Oracle integration
site/           public website (GitHub Pages)
docs/           ARCHITECTURE.md, user_guide.md
```

## Before using this with real patients' systems

This is an IT operations tool for support staff, not a medical device. Before production use in a hospital:

- Complete a privacy impact assessment (PHIPA in Ontario, HIPAA in the US) and a penetration test.
- Keep the backend on hospital infrastructure behind TLS and SSO. Do not host it on a public free tier; only the static website is public.
- Add NER-based redaction for free-text names; the current pattern-based redaction will miss some identifiers.
- Replace the shared API key with per-user tokens from the hospital identity provider.

## License

MIT. See [LICENSE](LICENSE).
