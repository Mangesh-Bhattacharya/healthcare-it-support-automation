# Architecture

## Goals

1. Detect incidents that affect patient care (RIS/PACS, Oracle, network, EMR interfaces) within seconds.
2. Keep patient data inside the hospital network. No calls to external AI vendors.
3. Never let the AI make the outcome worse than the deterministic rules would.
4. Run on Oracle Database, the hospital's system of record, with least-privilege access and a full audit trail.

## Real-time pipeline

Version 3 is event-driven. A line written to a log on a RIS server reaches the console in a fraction of a second; the AI analysis follows a few seconds later and updates the same ticket in place.

```mermaid
sequenceDiagram
  participant L as Log file / syslog
  participant C as Collector agent
  participant A as API (fast path)
  participant O as Oracle
  participant Q as LLM queue
  participant M as Ollama
  participant UI as Live console (SSE)
  L->>C: new line (tail -F, 200 ms poll / UDP)
  C->>A: POST /ingest (batched every 250 ms)
  A->>A: detect, redact, fingerprint
  alt open ticket with same fingerprint
    A->>O: occurrences + 1
    A-->>UI: ticket.recurred
  else new incident
    A->>O: insert with rule triage (P1 to P4, SLA clock starts)
    A-->>UI: ticket.created
    A->>Q: enqueue enrichment
  end
  Q->>M: fenced, redacted prompt
  M-->>Q: JSON triage
  Q->>O: update (escalate only, SLA tightened)
  Q-->>UI: ticket.enriched
  Note over A,UI: SLA watcher (every 5 s) emits sla.breached once per ticket
```

| Piece | Module | What it does |
|---|---|---|
| Collector agent | `src/collector.py` | Follows log files like `tail -F` (rotation, truncation, partial lines, UTF-8 safe), receives syslog over UDP, batches every 250 ms, retries with backoff and a bounded buffer |
| Fast path | `TicketManager.process_incident` | Redact, fingerprint, dedup against open tickets in a 10-minute window, insert with rule triage, publish. Runs in milliseconds and never waits on the model |
| Enrichment | `RealtimeEngine` + `TicketManager.enrich` | Bounded async queue drained by worker(s). If the queue is full, the ticket keeps its rule triage and the drop is counted |
| Event bus | `src/events.py` | Thread-safe fan-out to subscribers, bounded per-client queues (a slow browser loses its oldest events, never slows ingest), Last-Event-ID replay |
| Live stream | `GET /events` | Server-Sent Events with heartbeats; opened with a 60-second HMAC token from `POST /stream/token`, so the API key never appears in a URL; streams end after an hour to force re-auth |
| SLA watcher | `RealtimeEngine._sla_watcher` | Emits `sla.breached` exactly once per ticket |
| Live console | `src/static/console.*` at `/console` | Ticket board with ticking SLA clocks, live event feed, acknowledge/resolve; strict CSP (`script-src 'self'`), all text inserted with `textContent` |

### Measured on Oracle Database 23ai Free + qwen2.5:1.5b (2 CPU cores, no GPU)

| Path | Result |
|---|---|
| Log line written → ticket on the console | 115 to 260 ms (file tail), 65 to 97 ms (syslog UDP) |
| Log line written → local AI triage on the console | 5.8 to 7.6 s |
| 50 identical failed logins in one burst | 1 ticket, occurrence count 50, all events delivered within 480 ms |
| Patient identifiers in any streamed event | none |

The AI time depends on the model and hardware; a GPU or a smaller model brings it down. The ticket and its SLA clock never wait for it.

### Scaling limits

The event bus and the dedup lock are per process, so run one API replica (it handles the volume of a single hospital's IT logs comfortably). For several replicas, replace `EventBus` with Oracle Advanced Queuing or Redis pub/sub and move dedup into a `MERGE` statement on a unique `(fingerprint, open)` index.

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
| Ingest | `src/api.py` | API-key auth (constant-time compare), 512 KB body limit, security headers, audit actor = key fingerprint, SSE stream |
| Detect | `src/log_analyzer.py` | Regex rules, category, minimum severity |
| Privacy | `src/phi.py` | Redacts MRN, OHIP/health card, SSN, DOB, phone, email, names after "patient:", HL7 PID segments |
| AI | `src/llm_triage.py` | Ollama chat call in JSON mode, input sanitizing, strict Pydantic schema, severity floor, rule playbook fallback |
| Workflow | `src/ticket_manager.py` | Fast path vs enrichment, fingerprint dedup, priority mapping (P1 to P4), SLA due time, updates, breach detection, stats |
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

`docker-compose.yml` runs Oracle 23ai Free, Ollama, the API (with the live console at `/console`), the Streamlit dashboard and, with `--profile collector`, a collector agent. Ports bind to 127.0.0.1; put a TLS reverse proxy with hospital SSO in front. The API container is non-root, read-only, with all capabilities dropped.

The public website (`site/`) is a static page on GitHub Pages with synthetic data only. **The backend must not be hosted on a public free tier**: patient-adjacent data belongs on hospital infrastructure.

## Known limitations

- Pattern-based redaction misses free-text names that are not prefixed by "patient:". Add a clinical NER model (for example Presidio with a local spaCy model) before production.
- Single shared API key. Replace with per-user OIDC tokens from the hospital identity provider.
- Single API process for real-time delivery (see Scaling limits).
- Syslog over UDP is unauthenticated: keep it on the management network or relay through rsyslog with TLS.
- Not a medical device; no clinical decisions are made.
- No privacy impact assessment (PHIPA/HIPAA) or penetration test has been done yet.
