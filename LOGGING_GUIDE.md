# VCOMM Fleet Safety Analytics — Logging & Observability Guide

> **Who this guide is for**
>
> Anyone who needs to understand what the system is doing, debug a
> problem, or audit a request. No prior CloudWatch experience assumed.
>
> If you have not yet set up your AWS access, read **§4 of
> [CLIENT_GUIDE.md](CLIENT_GUIDE.md)** first.

---

## Table of Contents

1. [The 30-second mental model](#1-the-30-second-mental-model)
2. [Where every log lives — quick map](#2-where-every-log-lives--quick-map)
3. [How to view logs (3 ways)](#3-how-to-view-logs-3-ways)
4. [The backend log groups — what's in each](#4-the-backend-log-groups--whats-in-each)
5. [The frontend log group](#5-the-frontend-log-group)
6. [The 5 structured log streams (read these to debug anything)](#6-the-5-structured-log-streams-read-these-to-debug-anything)
7. [Useful CloudWatch Logs Insights queries](#7-useful-cloudwatch-logs-insights-queries)
8. [Tracing one request end-to-end](#8-tracing-one-request-end-to-end)
9. [What "good" looks like — log signatures of healthy traffic](#9-what-good-looks-like--log-signatures-of-healthy-traffic)
10. [What "bad" looks like — common error signatures](#10-what-bad-looks-like--common-error-signatures)
11. [Logging configuration & retention](#11-logging-configuration--retention)
12. [Logs that are NOT in CloudWatch](#12-logs-that-are-not-in-cloudwatch)

---

## 1. The 30-second mental model

The system writes **every log line to AWS CloudWatch Logs**. There are
two big buckets:

- **Backend logs** (the agent, the tools, the audit trail) → go to
  AgentCore Runtime log groups under
  `/aws/vendedlogs/bedrock-agentcore/runtime/...`
- **Frontend logs** (the Streamlit UI + FastAPI sidecar) → go to
  `/ecs/vcomm-poc-frontend`

Within the backend, the code uses a **disciplined logger naming**
convention: every Python file declares
`logger = logging.getLogger("vcomm.<area>")`. That means you can
filter logs by area (config, db, mcp, audit, cost, etc.) directly in
CloudWatch.

There are also **5 structured JSON log streams** (audit, cost,
tool_trace, classification, agent lifecycle). Each line is a JSON
object — perfect for CloudWatch **Logs Insights** queries (the SQL-ish
log search tool).

---

## 2. Where every log lives — quick map

| Component | CloudWatch Log Group | Region | What you'll see |
|-----------|----------------------|--------|-----------------|
| **AgentCore Runtime (backend)** | `/aws/vendedlogs/bedrock-agentcore/runtime/APPLICATION_LOGS/VcommPocBackendRuntime-9c49ytHyZ5-*` | `us-east-1` | All Python `logger.*` calls from the backend container, plus uvicorn HTTP access logs. The single richest source. |
| **AgentCore Runtime (system)** | `/aws/vendedlogs/bedrock-agentcore/runtime/SYSTEM_LOGS/VcommPocBackendRuntime-...` | `us-east-1` | AgentCore platform messages: container starts/stops, image pulls, health checks. Read when the runtime won't start. |
| **Streamlit UI + FastAPI** | `/ecs/vcomm-poc-frontend` | `us-east-1` | Every browser session, button click trace, AgentCore invocation request, and HTTP response from the UI side. |
| **Athena query history** | (not a log group — see Athena Console → Recent queries) | `us-east-1` | Every SQL the agent ran, scan size, duration, error. |
| **CloudTrail (admin actions)** | `aws-cloudtrail-logs-...` (your account default) | all | Audit trail of who edited a secret, deployed a runtime, etc. Useful for "who changed the playbook?". |

> The exact runtime suffix (`MT7IeO8GKG`, `stgmRv9E5Y`, etc.) changes
> when the runtime is recreated. Look it up in the AWS Bedrock Console
> → AgentCore → Runtimes, or run:
> ```bash
> aws logs describe-log-groups \
>     --log-group-name-prefix /aws/vendedlogs/bedrock-agentcore \
>     --region us-east-1 --profile vcomm
> ```

---

## 3. How to view logs (3 ways)

### 3.1 The AWS Console (easiest, no install)

1. Open the AWS Console → search **CloudWatch** → switch to region
   **us-east-1** (top right).
2. Sidebar → **Logs** → **Log groups**.
3. Search for `vcomm` — you'll see two groups:
   - `/aws/vendedlogs/bedrock-agentcore/runtime/APPLICATION_LOGS/VcommPocBackendRuntime-...`
   - `/ecs/vcomm-poc-frontend`
4. Click the one you want → click **Search log events** to see them
   live, or **View in Logs Insights** to run queries.

### 3.2 The CLI (best for tailing during a deploy)

After you've configured the AWS CLI (see CLIENT_GUIDE §5):

```bash
# Tail backend in real time
aws logs tail \
  /aws/vendedlogs/bedrock-agentcore/runtime/APPLICATION_LOGS/VcommPocBackendRuntime-9c49ytHyZ5-DEFAULT \
  --region us-east-1 --profile vcomm --follow

# Tail frontend
aws logs tail /ecs/vcomm-poc-frontend \
  --region us-east-1 --profile vcomm --follow

# Last 1 hour, no follow
aws logs tail /ecs/vcomm-poc-frontend \
  --region us-east-1 --profile vcomm --since 1h

# Filter for a specific request id
aws logs tail \
  /aws/vendedlogs/bedrock-agentcore/runtime/APPLICATION_LOGS/VcommPocBackendRuntime-9c49ytHyZ5-DEFAULT \
  --region us-east-1 --profile vcomm \
  --filter-pattern '"req-1735000000123"'
```

### 3.3 CloudWatch Logs Insights (best for analysis)

Logs Insights is a query language for logs. Most of the structured
logs in this system are written so you can run:

```
fields @timestamp, @message
| filter @message like /vcomm.audit/
| sort @timestamp desc
| limit 50
```

See **§7** below for ready-made queries.

---

## 4. The backend log groups — what's in each

Every backend log line has the format:

```
<TIMESTAMP> <LOGGER_NAME> [<LEVEL>] <message>
```

Set in
[agentcore_agent.py:47](agentcore-be/src/agentcore_agent.py:47):

```python
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s [%(levelname)s] %(message)s",
)
```

The `<LOGGER_NAME>` is the part you filter on. Here is **every logger
name** the backend uses:

| Logger name | Source file | What it logs |
|-------------|-------------|--------------|
| `vcomm.agentcore` | [agentcore_agent.py](agentcore-be/src/agentcore_agent.py) | Per-request lifecycle: `REQUEST [<id>] ...`, classification, tenant resolution, agent completion timing, tool count, cost. **Start here.** |
| `vcomm.audit` | [audit.py](agentcore-be/src/vcomm/audit.py) | One JSON object per request lifecycle event. The structured audit trail. |
| `vcomm.cost` | [cost/tracker.py](agentcore-be/src/vcomm/cost/tracker.py) | One JSON object per completed request: tokens, USD cost, per-cycle breakdown, pipeline. |
| `vcomm.config` | [config/config_loader.py](agentcore-be/src/vcomm/config/config_loader.py) | Secrets Manager loads, cache hits, version reports, fatal `ConfigurationError`s. |
| `vcomm.db` | [db/dynamodb.py](agentcore-be/src/vcomm/db/dynamodb.py) | Cross-account STS role assumption, DynamoDB query/scan calls. |
| `vcomm.athena` | [db/athena.py](agentcore-be/src/vcomm/db/athena.py) | Every SQL query, query ID, bytes scanned, elapsed time, returned row count. |
| `vcomm.discovery` | [discovery/scanner.py](agentcore-be/src/vcomm/discovery/scanner.py) | One-off table-discovery script (only fires when you run discovery manually). |
| `vcomm.mcp` | [mcp_server/server.py](agentcore-be/src/vcomm/mcp_server/server.py) | One log line for every tool invocation by the LLM (`list_tables called`, `get_severity_weights called`, `query_driver_events ...`). |
| `vcomm.tool_trace` | [mcp_server/server.py:50](agentcore-be/src/vcomm/mcp_server/server.py:50) | Structured JSON object per tool call: tool name, params, SQL (if Athena), result summary, `is_zero_result` flag. The deep observability stream. |
| `vcomm.mcp_pool` | [mcp_pool.py](agentcore-be/src/vcomm/mcp_pool.py) | Worker subprocess creation/eviction per tenant. |
| `vcomm.session` | [session/store.py](agentcore-be/src/vcomm/session/store.py) | Multi-turn chat session save/load events. |
| `vcomm.guard.recommendations` | [guard/recommendations.py](agentcore-be/src/vcomm/guard/recommendations.py) | When the post-filter rewrites or drops bullets the model produced. |
| `uvicorn.error`, `uvicorn.access` | uvicorn (the HTTP server) | Health-check probes, raw HTTP traffic. Mostly noise — `vcomm.agentcore` filters out the loudest probes. |

---

## 5. The frontend log group

Log group: `/ecs/vcomm-poc-frontend`, region `us-east-1`.

The frontend container runs **two services side by side**:

- `streamlit` on port 8501 (the chat UI)
- `uvicorn api:app` on port 8080 (the FastAPI `/chat` and `/health`
  endpoints)

Loggers used:

| Logger | What it logs |
|--------|--------------|
| `app` ([app.py](ui-frontend/src/app.py)) | Streamlit page lifecycle: every AgentCore invocation, raw response preview (first 300 chars), exceptions. Look for `Invoking AgentCore Runtime: ...  session=...`. |
| `api` ([api.py](ui-frontend/src/api.py)) | FastAPI requests: `POST /chat tenant=... session=...`, raw AgentCore response, errors. |
| `streamlit` (built-in) | Page renders, websocket connects, file changes. |
| `uvicorn` (built-in) | HTTP access logs for the FastAPI sidecar. |

> **Note**: the frontend logger names are bare module names
> (`__name__`), not `vcomm.*`. To filter for them you usually grep on
> the **message** content (e.g. `Invoking AgentCore`, `POST /chat`).

---

## 6. The 5 structured log streams (read these to debug anything)

Each of these emits one **JSON object per line**. Because they're
JSON, you can filter and aggregate in CloudWatch Logs Insights with
`parse @message '*' as data` and then index into fields.

### 6.1 `vcomm.audit` — request lifecycle

Two kinds of records.

**Lightweight** — one per lifecycle event (classification, tenant
errors, pool checkout timeouts):

```json
{
  "timestamp": "2026-04-25T10:14:32.554+00:00",
  "epoch_ms": 1735133672554,
  "request_id": "req-1735133672554",
  "tenant_id": "default",
  "operation": "classify",
  "status": "out_of_scope",
  "latency_ms": 7,
  "detail": ""
}
```

**Full lifecycle** — one per **completed** request, with everything:

```json
{
  "timestamp": "2026-04-25T10:14:42.220+00:00",
  "request_id": "req-1735133672554",
  "tenant_id": "default",
  "query_length": 33,
  "response_length": 1804,
  "status": "ok",
  "latency_ms": 9665,
  "category": "answerable",
  "tool_call_count": 3,
  "tool_names": ["list_tables", "rank_drivers", "get_driver_profile"],
  "input_tokens": 12533,
  "output_tokens": 482,
  "estimated_cost_usd": 0.045231,
  "config_version": "app=1.0,playbook=1.0,prompts=1.0",
  "llm_cycles": 4,
  "per_cycle_tokens": [...],
  "tool_stats": {...},
  "tool_calls_full": [...],
  "query_text": "Who are my riskiest drivers?"
}
```

Use this stream for **billing reconciliation, request audit, and "what
did the user actually ask?"**.

The full schema is in [audit.py:52](agentcore-be/src/vcomm/audit.py:52).

### 6.2 `vcomm.cost` — per-request cost

Emitted once per request from
[cost/tracker.py](agentcore-be/src/vcomm/cost/tracker.py). Subset of
the audit record focused on cost:

```json
{
  "request_id": "req-...",
  "tenant_id": "default",
  "question_category": "answerable",
  "input_tokens": 12533,
  "output_tokens": 482,
  "thinking_tokens": 0,
  "tool_call_count": 3,
  "tool_names": ["list_tables", "rank_drivers", ...],
  "estimated_cost_usd": 0.045231,
  "latency_ms": 9665,
  "config_version": "app=1.0,playbook=1.0,prompts=1.0",
  "llm_cycles": 4,
  "per_cycle_tokens": [
    {"cycle":1,"input_tokens":3320,"output_tokens":215,"cost_usd":0.013185,"duration_seconds":2.341}
  ],
  "tool_stats": {
    "rank_drivers": {"calls":1,"successes":1,"errors":0,"total_time_seconds":4.211}
  },
  "pipeline": [
    {"step":1,"stage":"classification"},
    {"step":2,"stage":"prompt_loading"},
    {"step":3,"stage":"llm_cycle","cycle":1,"input_tokens":3320,"output_tokens":215,"cost_usd":0.013185},
    {"step":4,"stage":"tool_execution","tool":"rank_drivers"},
    ...
  ]
}
```

Use this for **dashboards** and **monthly cost reports**.

### 6.3 `vcomm.tool_trace` — every tool call, structured

Emitted by `_log_tool_trace(...)` in
[mcp_server/server.py:326](agentcore-be/src/vcomm/mcp_server/server.py:326)
for each tool invocation:

```json
{
  "event": "tool_trace",
  "tool": "rank_drivers",
  "params": {"metric": "violations", "limit": 10, "start_ts": 1717200000, "end_ts": 1719791999},
  "sql": "SELECT driver, COUNT(*) ... FROM all_violations WHERE ts BETWEEN ...",
  "result_summary": {"total": 17, "rows": 17},
  "is_zero_result": false,
  "athena_meta": {"query_id": "abc-123", "data_scanned_bytes": 15728640, "elapsed_seconds": 4.21}
}
```

This is the **single best stream for debugging false-zero answers**:
filter for `is_zero_result: true` and you get every tool call that
returned nothing — usually the cause of "I have no data" answers.

### 6.4 `vcomm.athena` — every SQL query

Already shown above. Two log lines per query: a "starting" line with
the SQL, and a "completed" line with timing and bytes scanned. Cross-
reference the `query_id` field with the Athena Console for the full
result set.

### 6.5 Classification log

Single line, emitted by `vcomm.orchestration.orchestrator` (logger
name: `vcomm.orchestration.orchestrator`):

```
Question classified as out_of_scope (reason=Not fleet safety related): What is the weather...
```

or

```
Question classified as answerable: Who are my riskiest drivers?
```

The patterns come from
`vcomm/app-config → out_of_scope_patterns` in Secrets Manager.

---

## 7. Useful CloudWatch Logs Insights queries

Open the AWS Console → CloudWatch → Logs Insights, pick the log group
on the right, paste a query, hit **Run**.

### 7.1 The 20 most recent completed requests with cost

```
fields @timestamp, @message
| filter @message like /vcomm.audit/ and @message like /response_length/
| parse @message /"request_id":"(?<rid>[^"]+)".*"tenant_id":"(?<tid>[^"]+)".*"latency_ms":(?<latency>\d+).*"estimated_cost_usd":(?<cost>[\d\.]+)/
| display @timestamp, rid, tid, latency, cost
| sort @timestamp desc
| limit 20
```

### 7.2 Total spend in the last 24 hours, by tenant

```
fields @timestamp, @message
| filter @message like /vcomm.cost/ and @message like /estimated_cost_usd/
| parse @message /"tenant_id":"(?<tid>[^"]+)".*"estimated_cost_usd":(?<cost>[\d\.]+)/
| stats sum(cost) as total_usd, count(*) as requests by tid
```

### 7.3 Slowest 20 requests in the last hour

```
fields @timestamp, @message
| filter @message like /vcomm.audit/ and @message like /response_length/
| parse @message /"latency_ms":(?<latency>\d+).*"query_text":"(?<q>[^"]*)"/
| sort latency desc
| limit 20
| display @timestamp, latency, q
```

### 7.4 Tools that returned zero results (false-zero detector)

```
fields @timestamp, @message
| filter @message like /vcomm.tool_trace/ and @message like /"is_zero_result":true/
| parse @message /"tool":"(?<tool>[^"]+)".*"params":(?<params>\{[^\}]*\})/
| stats count(*) as zero_count by tool
| sort zero_count desc
```

### 7.5 Athena queries that took more than 10 seconds

```
fields @timestamp, @message
| filter @message like /vcomm.athena/ and @message like /returned/
| parse @message /id=(?<qid>[a-f0-9-]+).*returned (?<rows>\d+) rows in (?<sec>[\d\.]+)s/
| filter sec > 10
| sort sec desc
```

### 7.6 Out-of-scope classifications (what users tried to ask that got refused)

```
fields @timestamp, @message
| filter @message like /classified as out_of_scope/
| parse @message /reason=(?<reason>[^)]+)\): (?<question>.*)/
| stats count(*) as hits by reason
| sort hits desc
```

### 7.7 Errors and exceptions

```
fields @timestamp, @message
| filter @message like /\[ERROR\]/ or @message like /EXCEPTION/ or @message like /Traceback/
| sort @timestamp desc
| limit 50
```

### 7.8 Tail one request end to end (replace req-id)

```
fields @timestamp, @message
| filter @message like /req-1735133672554/
| sort @timestamp asc
```

---

## 8. Tracing one request end-to-end

Every request gets a **request_id** like `req-1735133672554` (the
millisecond Unix timestamp at the moment the request hit the agent).
The same id appears in every related log line.

A typical successful request emits this sequence in
`/aws/vendedlogs/bedrock-agentcore/runtime/APPLICATION_LOGS/...`:

```
vcomm.agentcore [INFO]  REQUEST [req-1735133672554] Query: Who are... (session=session-abc123)
vcomm.config    [INFO]  Loaded secret 'vcomm/app-config' (version=1.0)        ← cache miss only
vcomm.config    [INFO]  All config secrets validated successfully (...)
vcomm.agentcore [INFO]  Tenant resolved: default
vcomm.orchestration.orchestrator [INFO] Question classified as answerable: ...
vcomm.agentcore [INFO]  System prompt cached for tenant default (24187 chars) ← first request only
vcomm.mcp_pool  [INFO]  Created MCP worker for tenant default (1/3 in bucket, 1 total)
vcomm.mcp       [INFO]  list_tables called
vcomm.tool_trace [INFO] {"event":"tool_trace","tool":"list_tables", ...}
vcomm.mcp       [INFO]  rank_drivers called
vcomm.athena    [INFO]  Athena SQL [vcomm_analytics]: SELECT driver, COUNT(*) ...
vcomm.athena    [INFO]  Athena query completed in 4.2s, scanned 15,728,640 bytes (id=abc-123)
vcomm.tool_trace [INFO] {"event":"tool_trace","tool":"rank_drivers","sql":"SELECT...", "result_summary":{"total":17}}
vcomm.agentcore [INFO]  Agent completed in 9665ms, response: 1804 chars, tools: 2, cycles: 3, cost: $0.0452
vcomm.agentcore [INFO]  FULL_TOOL_TRACE [req-1735133672554]: [...]
vcomm.audit     [INFO]  {"timestamp":"...","request_id":"req-...","status":"ok",...}     ← FULL audit record
vcomm.cost      [INFO]  {"request_id":"req-...","input_tokens":12533,...}                ← cost record
vcomm.agentcore [INFO]  REQUEST [req-1735133672554] ok | 9665ms | 1804 chars | cfg=app=1.0,playbook=1.0,prompts=1.0
```

To see exactly this, paste the request id into Logs Insights query
**§7.8** above.

---

## 9. What "good" looks like — log signatures of healthy traffic

| Signal | Healthy value |
|--------|---------------|
| `vcomm.agentcore` `REQUEST ... ok` lines | Match 1:1 with completed requests, latency 2-30s |
| Cache hits | After first request, no `Loaded secret` lines for 5 minutes (cache TTL) |
| Worker pool | One `Created MCP worker` per tenant on first traffic, then no creation lines until eviction |
| `vcomm.athena` queries | 1-30s, scanning under 100MB for typical fleet queries |
| Tool zero-result rate | <10% — the LLM occasionally explores empty tables, that's fine |
| Cost per request | $0.01-$0.10 typical; $0.20+ usually means the model went down a long correlation chain |

If you see a `vcomm.config [WARNING] driver_names unavailable from
playbook` line during normal operation, the playbook is missing the
`driver_names` section — driver display names will fall back to
`Driver <code>`.

---

## 10. What "bad" looks like — common error signatures

### 10.1 Container won't start

In **SYSTEM_LOGS** (not APPLICATION_LOGS):

```
exec /usr/local/bin/python: exec format error
```

→ The image is x86, not ARM64. Rebuild with
`docker build --platform linux/arm64 ...`.

### 10.2 All requests die immediately

```
vcomm.agentcore [CRITICAL] Configuration unavailable: Cannot load config from Secrets Manager (secret=vcomm/app-config, region=us-east-1): ...
```

→ Either the IAM role on the runtime cannot read Secrets Manager, the
secret was deleted, or the region env var is wrong. Check `CONFIG_SECRET_REGION`
on the runtime (default `us-east-1`), and the IAM trust policy.

### 10.3 Pool checkout timeout

```
vcomm.audit [INFO] {... "operation":"pool_checkout","status":"timeout","detail":"busy" ...}
```

The user gets the friendly message
`The system is currently busy processing other requests. Please try again shortly.`
→ Concurrent request volume exceeded `mcp_pool.max_workers_per_tenant`
(default 3) for the same tenant. Raise the limit in `vcomm/app-config`.

### 10.4 ALB 60-second timeout

The end user sees a generic 504 from the load balancer; the
**backend log shows the request was still running**. Fix: cache the
slow query (Athena CTAS in
[scripts/setup_athena.py](scripts/setup_athena.py) shows
`driver_monthly_summary`), or reduce the time window the user is
asking for.

### 10.5 "I cannot answer that question"

Look for `Question classified as out_of_scope` in the runtime log.
The `reason` is the regex pattern that matched. Adjust the patterns
in `vcomm/app-config → out_of_scope_patterns` to make a question
in-scope.

### 10.6 The model invents data

This usually shows up as the model fabricating a driver name or a
weight. Cross-check by querying the `tool_trace` log: if no tool was
called for that data, the model invented it. Mitigations:

1. Strengthen the prompt section (`vcomm/prompts → driver_rendering`,
   `severity_rules`) telling the model it MUST call `get_severity_weights`
   before describing severity.
2. Add the specific phrasing to the playbook's `limitations.yaml`.

### 10.7 Recommendations being silently rewritten

```
vcomm.guard.recommendations [WARNING] recommendations guard rewrote response [req-...]: removed=2 patterns=['weather','procurement']
```

This is intentional — the guard drops infrastructure / weather /
regulatory bullets. If a legitimate bullet is being dropped, edit the
blacklist in
[guard/recommendations.py](agentcore-be/src/vcomm/guard/recommendations.py).

### 10.8 Driver showing up as `Driver <code>` instead of a Hebrew name

```
vcomm.mcp [INFO] Loaded 0 driver name mappings
```

The `driver_names` playbook section is empty. Re-run
`convert_driver_names.py` and `setup_secrets_manager.py` (see
CLIENT_GUIDE §8.4).

---

## 11. Logging configuration & retention

### 11.1 Levels

The backend hard-codes `logging.basicConfig(level=logging.INFO)` in
[agentcore_agent.py:47](agentcore-be/src/agentcore_agent.py:47). To get
more verbose output during a debug session:

- Set the **AgentCore Runtime environment variable** `DEBUG_FULL_LOGGING=1`
  → makes `vcomm.audit` include the full unredacted record (see
  [audit.py:27](agentcore-be/src/vcomm/audit.py:27)).
- Or change the `level=` to `DEBUG`, rebuild the container, redeploy.
  Don't leave DEBUG on in production — it's noisy and expensive.

### 11.2 Retention

Default retention on AgentCore Runtime log groups is **7 days** (set
in [DEPLOYMENT.md:50](DEPLOYMENT.md:50)). For longer retention, run:

```bash
aws logs put-retention-policy \
    --log-group-name "/aws/vendedlogs/bedrock-agentcore/runtime/APPLICATION_LOGS/VcommPocBackendRuntime-9c49ytHyZ5-DEFAULT" \
    --retention-in-days 90 \
    --region us-east-1 --profile vcomm
```

The frontend log group `/ecs/vcomm-poc-frontend` typically also
defaults to 7 days. Same `put-retention-policy` command works for it.

### 11.3 Filtering noise

The backend already silences uvicorn's "Invalid HTTP request" lines
caused by AWS's TCP probes (see
[agentcore_agent.py:54-62](agentcore-be/src/agentcore_agent.py:54)).
If you see other noise you want gone, follow that pattern: add a
`logging.Filter` in `agentcore_agent.py`.

---

## 12. Logs that are NOT in CloudWatch

These exist outside CloudWatch and you'll occasionally need them:

| Where | What | How to access |
|-------|------|---------------|
| **Athena Console → Recent queries** | Per-query SQL, scan size, error message, result preview | AWS Console → Athena → Query history; switch workgroup to `vcomm-analytics` |
| **S3: `vcomm-poc-analytics-610019588209/athena-results/`** | Raw Athena result CSV files (one per query) | AWS Console → S3 |
| **DynamoDB CloudWatch metrics** | Read/write capacity, throttles | CloudWatch → Metrics → DynamoDB → choose table |
| **Bedrock model invocation logs** | The raw model conversation (if model invocation logging is enabled in the Bedrock console) | Bedrock → Settings → Model invocation logging. Currently NOT enabled by default. |
| **CodeBuild build logs** | If using the CICD pipeline, every container build's logs | CodeBuild → Build history |
| **Local script logs** | `convert_playbooks.py`, `setup_secrets_manager.py`, etc. | Just stdout/stderr in your terminal |

---

## Quick reference card

Pin this somewhere:

```
Backend log group:  /aws/vendedlogs/bedrock-agentcore/runtime/APPLICATION_LOGS/VcommPocBackendRuntime-9c49ytHyZ5-DEFAULT
Frontend log group: /ecs/vcomm-poc-frontend
Region:             us-east-1

Tail backend:
  aws logs tail <backend-log-group> --region us-east-1 --profile vcomm --follow

Find one request:
  aws logs tail <log-group> --region us-east-1 --profile vcomm \
      --filter-pattern '"req-1735133672554"'

Top loggers to filter on:
  vcomm.agentcore  ← lifecycle (start here)
  vcomm.audit      ← structured audit JSON
  vcomm.cost       ← per-request cost JSON
  vcomm.tool_trace ← every tool call JSON
  vcomm.athena     ← every SQL query
  vcomm.config     ← config errors

Common fields to extract in Logs Insights:
  request_id, tenant_id, latency_ms, estimated_cost_usd, tool_names, status, category
```

If anything in this guide is wrong or unclear, treat it as a bug —
operational docs are only useful when they match reality. See also
the sister document **[CLIENT_GUIDE.md](CLIENT_GUIDE.md)** for setting
up access and operating the system.
