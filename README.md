# Healthcare IT Support Automation

Real-time, private AI incident triage for hospital IT: a collector agent streams logs from RIS/PACS, Oracle, network and EMR systems; each incident is redacted, deduplicated and filed as a prioritized, SLA-tracked ticket in **Oracle Database** within a fraction of a second, pushed live to the support console, then analyzed by a **self-hosted open-weight LLM**.

[![CI](https://github.com/Mangesh-Bhattacharya/healthcare-it-support-automation/actions/workflows/ci.yml/badge.svg)](https://github.com/Mangesh-Bhattacharya/healthcare-it-support-automation/actions/workflows/ci.yml)
![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)

**Website:** https://mangesh-bhattacharya.github.io/healthcare-it-support-automation/

[![Website screenshot](docs/assets/website-screenshot.png)](https://mangesh-bhattacharya.github.io/healthcare-it-support-automation/)

## Live console

![Live console](docs/assets/console-screenshot.png)

The console at `/console` updates over Server-Sent Events: new tickets appear as they are detected, SLA clocks tick, AI triage lands on the same ticket when the model finishes, and repeats show as "seen N times" instead of new tickets.

## What it does

| Step | What happens |
|---|---|
| 1. Collect | The collector agent follows log files (rotation-safe, like `tail -F`) and receives syslog over UDP, shipping lines every 250 ms |
| 2. Detect | Rules flag ORA- errors, PACS/RIS failures, crashes, full disks, memory exhaustion and failed logins, and set a minimum severity |
| 3. Redact | MRNs, health card numbers, DOB, names, phone numbers, emails and HL7 PID segments are replaced before storage, streaming or prompting |
| 4. Correlate | Repeats of an open incident (timestamps, IPs and counters ignored) bump an occurrence count instead of opening a new ticket, so a log storm is one ticket |
| 5. Ticket | P1 to P4 ticket in Oracle with an SLA clock and an append-only audit trail, pushed to every open console immediately |
| 6. AI triage | In the background, a local model (Llama 3.1, Mistral, Qwen via Ollama) adds a summary, probable cause and next steps. It can escalate severity, never lower it; prompt injection is filtered; if the model is slow or down, the rule playbook stands |

### Measured latency

On Oracle Database 23ai Free with `qwen2.5:1.5b` on 2 CPU cores (no GPU), across two full runs:

| Path | Result |
|---|---|
| Log line written → ticket on the console | 115 to 260 ms (file tail), 65 to 97 ms (syslog UDP) |
| Log line written → AI triage on the console | 5.8 to 7.6 s |
| 50 identical failed logins in one burst | 1 ticket, seen 50 times, all events within 480 ms |

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the full design, guardrail order and Oracle hardening.

## Tech stack

| Component | Technology |
|---|---|
| Database | Oracle Database 23ai / 19c (python-oracledb thin mode); SQLite for demos and tests |
| AI | Ollama with open-weight models (default `llama3.1:8b`), JSON mode, Pydantic-validated output |
| Real time | Collector agent (file tail + syslog UDP), async enrichment queue, Server-Sent Events, SLA watcher |
| API | FastAPI, API-key auth, short-lived stream tokens, security headers, strict CSP on the console |
| Consoles | Live web console (`/console`); Streamlit dashboard for reporting |
| Deployment | Docker Compose (Oracle Free, Ollama, API, dashboard, optional collector) |
| CI | Ruff, Bandit, pytest with an Oracle 23ai Free service container |

## Quick start

### Demo mode (SQLite, no LLM needed)

Needs Python 3.11 or newer. These commands are for Ubuntu, Debian and WSL. Run them all in the same terminal.

**1. Install**

```bash
sudo apt update && sudo apt install -y git python3-venv
git clone https://github.com/Mangesh-Bhattacharya/healthcare-it-support-automation.git
cd healthcare-it-support-automation
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
```

The virtual environment is required: recent Ubuntu and Debian releases block `pip install` outside one (`externally-managed-environment`).

**2. Start the server**

```bash
export HCIT_API_KEY=$(python -c "import secrets;print(secrets.token_urlsafe(32))")
uvicorn --factory src.api:create_app --port 8000 > /tmp/hcit-api.log 2>&1 &
sleep 3
echo "Console key: $HCIT_API_KEY"
```

Open <http://localhost:8000/console> and paste the key. It is a random password generated on your machine, not an account with any outside service.

**3. Send a test incident**

```bash
touch /tmp/ris.log
python -m src.collector --file /tmp/ris.log --source demo &
sleep 2
echo "$(date '+%F %T') CRITICAL PACS Service terminated unexpectedly" >> /tmp/ris.log
```

The ticket appears on the console within a second. Without Ollama running it shows "AI model unavailable, rule playbook used", which is expected in demo mode.

**4. Stop the demo**

```bash
kill %1 %2
```

If you open a new terminal, run `source .venv/bin/activate` again and set `HCIT_API_KEY` to the same key. If the console does not load, check `/tmp/hcit-api.log`.

### Full stack (Oracle + local LLM), on a server inside the hospital network

```bash
cp .env.example .env        # set real passwords and API key
docker compose up -d
docker compose exec ollama ollama pull llama3.1:8b
# live console: http://localhost:8000/console

# on each server whose logs you want to watch:
HCIT_API_KEY=... python -m src.collector --api http://hcit-api:8000 \
    --file /var/log/ris/app.log --syslog-udp 5514 --syslog-bind 10.0.5.20 --source ris-app-01
```

Upgrading from v2: the new Oracle columns are added automatically at startup; existing tickets are kept.

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | DB and LLM status (no auth) |
| POST | `/ingest` | Analyze log text; create or correlate tickets (used by the collector) |
| GET | `/tickets`, `/tickets/{id}` | List or read tickets |
| PATCH | `/tickets/{id}` | Update status or assignee |
| GET | `/stats`, `/audit` | Metrics (incl. queue depth, enrichment latency, subscribers) and audit trail |
| POST | `/stream/token` | 60-second token for the event stream |
| GET | `/events?token=` | Server-Sent Events: `ticket.created`, `ticket.recurred`, `ticket.enriched`, `ticket.updated`, `sla.breached` |
| GET | `/console` | Live web console |

All endpoints except `/health` and the console's static files require the `X-API-Key` header. The event stream uses a short-lived token instead, because browsers cannot send headers on an EventSource. Interactive docs at `/docs`.

## Testing

```bash
pytest -q                                   # unit tests (SQLite, mocked LLM)
HCIT_ORACLE_PASSWORD=... pytest -q          # also runs the Oracle integration test
```

The 43 tests cover detection rules, PHI redaction, LLM guardrails (hostile, invalid and downgraded model answers), deduplication, background enrichment, the event bus (slow clients, cross-thread publishing, replay), stream tokens, an SSE round trip over a real server, the collector (rotation, truncation, split UTF-8, retries), API auth and an Oracle round trip. The full real-time path, including the v2-to-v3 Oracle migration, has been run against Oracle Database 23ai Free and a live `qwen2.5:1.5b` model in Ollama.

## Project structure

```
src/            api.py, collector.py, realtime.py, events.py, stream_auth.py, ticket_manager.py,
                log_analyzer.py, phi.py, llm_triage.py, db.py, config.py
src/static/     live console (HTML, CSS, JS)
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
- Keep syslog UDP on the management network (it is unauthenticated), or relay through rsyslog with TLS.

## License

MIT. See [LICENSE](LICENSE).
