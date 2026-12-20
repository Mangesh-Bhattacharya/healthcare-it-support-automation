# Architecture

## Goals

1. Detect incidents that affect patient care (RIS/PACS, Oracle, network, EMR interfaces) within seconds.
2. Keep patient data inside the hospital network. No calls to external AI vendors.
3. Never let the AI make the outcome worse than the deterministic rules would.
4. Run on Oracle Database, the hospital's system of record, with least-privilege access and a full audit trail.

## Components

```mermaid
flowchart LR
  subgraph Sources
    W[Windows Event logs]
    N[Network devices]
    R[RIS / PACS apps]
  end
  subgraph Hospital network
    API[FastAPI service<br/>src/api.py]
    LA[Log analyzer<br/>rules + min severity]
    PHI[PHI redaction<br/>src/phi.py]
    LLM[Triage engine<br/>src/llm_triage.py]
    OL[(Ollama<br/>open-weight LLM)]
    ORA[(Oracle Database 23ai/19c<br/>tickets, audit_log)]
    UI[Streamlit console]
  end
  W & N & R -->|POST /ingest + API key| API
  API --> LA --> PHI --> LLM
  LLM -->|fenced, redacted prompt| OL
  LLM -->|validated, floored result| ORA
  UI --> ORA
```

| Layer | Module | Responsibility |
|---|---|---|
| Ingest | `src/api.py` | API-key auth (constant-time compare), 512 KB body limit, security headers, audit actor = key fingerprint |
| Detect | `src/log_analyzer.py` | Regex rules, category, minimum severity |
| Privacy | `src/phi.py` | Redacts MRN, OHIP/health card, SSN, DOB, phone, email, names after "patient:", HL7 PID segments |
| AI | `src/llm_triage.py` | Ollama chat call in JSON mode, input sanitizing, strict Pydantic schema, severity floor, rule playbook fallback |
| Workflow | `src/ticket_manager.py` | Priority mapping (P1 to P4), SLA due time, updates, breach detection, stats |
| Storage | `src/db.py` | `OracleRepository` (python-oracledb thin mode, connection pool, bind variables, `RETURNING INTO`, JSON-checked CLOB) and `SQLiteRepository` with the same interface |

## AI guardrails, in order

1. **Redact** the log line (PHI never reaches the prompt or the database).
2. **Sanitize**: truncate to 1,000 characters, replace instruction-like phrases (`ignore previous instructions`, role tags, code fences) with `[FILTERED]`, escape angle brackets.
3. **Fence**: the system prompt says the content inside `<log>` is data only.
4. **Validate**: the answer must parse as JSON and match the `Triage` schema (enum severity, length limits, max 5 steps). Otherwise the rule playbook is used.
5. **Floor**: the model can raise severity, never lower it below the rule engine.
6. **Re-redact** the model's text before storing it.
7. **Advisory only**: nothing the model returns is executed.

The client uses `trust_env=False`, so prompts cannot be sent through an outbound proxy picked up from the environment.

## Oracle Database

- Connects as a dedicated schema user (`HCIT_APP`), never SYS/SYSTEM.
- Schema in `sql/oracle_schema.sql`; also created idempotently at startup (ORA-00955 ignored).
- Recommended DBA hardening: TDE on the tablespace, native network encryption or TCPS, a Unified Auditing policy on `TICKETS`, and revoke UPDATE/DELETE on `AUDIT_LOG` from the app user.

## Deployment

`docker-compose.yml` runs Oracle 23ai Free, Ollama, the API and the console. Ports bind to 127.0.0.1; put a TLS reverse proxy with hospital SSO in front. The API container is non-root, read-only, with all capabilities dropped.

The public website (`site/`) is a static page on GitHub Pages with synthetic data only. **The backend must not be hosted on a public free tier**: patient-adjacent data belongs on hospital infrastructure.

## Known limitations

- Pattern-based redaction misses free-text names that are not prefixed by "patient:". Add a clinical NER model (for example Presidio with a local spaCy model) before production.
- Single shared API key. Replace with per-user OIDC tokens from the hospital identity provider.
- Not a medical device; no clinical decisions are made.
- No privacy impact assessment (PHIPA/HIPAA) or penetration test has been done yet.
