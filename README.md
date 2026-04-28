# VCOMM Fleet Safety Analytics

Production-grade, multi-tenant AI agent system for fleet safety and driver
behavioral analytics, powered by AWS Bedrock AgentCore and DynamoDB.
Architecture follows the Alidade MVP pattern.

## Architecture

```
                         API / Streamlit UI
                               |
                      BedrockAgentCoreApp
                               |
                        agentcore_agent.py
                      (config validation, tenant
                       resolution, classification,
                       session management, audit)
                               |
                 +-------------+-------------+
                 |                           |
         MCP Pool (per-tenant)      Secrets Manager
         semaphore-guarded          (app-config, playbook,
         stdio subprocesses          prompts)
                 |
         FastMCP Server (stdio)
         25 domain-specific tools
                 |
         vcomm.db.dynamodb
         (STS cross-account role)
                 |
         DynamoDB (us-east-1)
         14 FC_* tables
         account 610019588209
```

**Key design principles:**

- Alidade-aligned architecture (config in Secrets Manager, playbook-driven prompts, MCP pool, session store, audit logging)
- Discovery-first playbooks (initial scan builds domain knowledge)
- Context-aware insight enrichment (relevant context, not noise)
- Explicit trend/predictive support (week-over-week, trajectory warnings)
- Simple-first DynamoDB access (pagination only where needed)

## Package Structure

```
agentcore-be/src/
  agentcore_agent.py          # Entry point (BedrockAgentCoreApp)
  vcomm/
    config/config_loader.py   # Secrets Manager config (TTL-cached)
    cost/tracker.py           # Token cost estimation
    db/dynamodb.py            # Cross-account DynamoDB access layer
    discovery/scanner.py      # One-time table discovery scanner
    mcp_server/server.py      # FastMCP stdio server (25 tools)
    mcp_pool.py               # Per-tenant MCP worker pool
    orchestration/orchestrator.py  # Question classifier
    playbook/*.yaml           # 5 domain playbooks
    prompt/system_prompt.py   # Playbook-driven prompt builder
    session/store.py          # In-memory session store
    audit.py                  # Structured JSON audit logging

agentcore-be/scripts/
    convert_playbooks.py      # Merge YAMLs -> JSON for Secrets Manager
    generate_app_config.py    # Generate app-config secret template
    generate_prompts_secret.py # Generate prompts secret template
    setup_secrets_manager.py  # Upload all secrets to SM

validation/
    questions.json            # 24 validation questions from PDF
    validation_harness.py     # LLM-evaluated validation pipeline
```

## Quick Start

### Prerequisites

- Python 3.10+
- AWS SSO access (profile `corp-ai-sandbox-devops`)
- DynamoDB cross-account role in account 610019588209

### Setup

```powershell
# 1. Create venv
py -3 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r agentcore-be/requirements.txt

# 2. Login to AWS SSO
aws sso login --profile proxy-corp-ai-devops

# 3. Set environment
$env:AWS_PROFILE = "corp-ai-sandbox-devops"
$env:PYTHONPATH = "$PWD\agentcore-be\src"
```

### Run Discovery (one-time)

```powershell
python -m vcomm.discovery.scanner --output agentcore-be/src/vcomm/discovery/discovery_report.json
```

### Generate and Upload Secrets

```powershell
cd agentcore-be

# Generate JSON templates
python scripts/generate_app_config.py -o scripts/output/app-config.json
python scripts/convert_playbooks.py -o scripts/output/playbook.json
python scripts/generate_prompts_secret.py -o scripts/output/prompts.json

# Upload to Secrets Manager (dry-run first)
python scripts/setup_secrets_manager.py --input-dir scripts/output --dry-run
python scripts/setup_secrets_manager.py --input-dir scripts/output
```

### Run Validation

```powershell
cd validation
python validation_harness.py --questions questions.json --limit 5
```

## DynamoDB Tables

14 tables in account 610019588209 (us-east-1), all sharing the schema:
- Partition key: `driver` (S)
- Sort key: `ts` (N)
- GSI: `Vehicle_ID-ts-index`

| Table | Signal Type | Items |
|-------|-------------|------:|
| FC_Vehicle_drive_agg | Driving sessions | 20.8M |
| FC_Vehicle_dangerous_app_agg | Dangerous approach | 24,750 |
| FC_Harsh_turn_maneuvers_agg | Harsh turns | 13,023 |
| FC_Vehicle_over_speeding_agg | Over-speeding | 5,431 |
| FC_Vehicle_Curve_speeding_agg | Curve speeding | 783 |
| FC_Harsh_braking_agg | Harsh braking | 454 |
| FC_Vehicle_stop_sign_agg | Stop sign | 122 |
| FC_Vehicle_No_entry_Signs_violation_detection_agg | No-entry sign | 2 |
| FC_Vehicle_No_Left_UTurn_violation_detection_agg | No left U-turn | 3 |
| FC_Vehicle_No_Right_UTurn_violation_detection_agg | No right U-turn | 3 |

20 unique drivers, 10 vehicles. Data period: June 2025, Israel.

## Configuration (Secrets Manager)

| Secret | Content |
|--------|---------|
| `vcomm/app-config` | Model params, MCP pool sizing, session TTL, cost limits, DynamoDB config, out-of-scope patterns |
| `vcomm/playbook` | 6 playbook sections (table definitions, driver behavior model with `severity_weights` + `fleet_safety_score`, correlation rules, analytics rules with `anomaly_detection` z-thresholds + `location_rendering` city boundaries, limitations, `driver_names`) |
| `vcomm/prompts` | Prompt section texts (including `driver_rendering`, `severity_rules`, `recommendations_scope`, `language_mode`, `response_format_hebrew`, `silent_insights_rule`, `location_city_only`), refusal template |

## v11 Final Gap Closure — Quick Reference

The POC ships with 5 client-acceptance gaps closed (see
`IMPLEMENTATION_STATUS.md` §v11 for the full breakdown):

1. **Driver-name enrichment** — every tool response carries `driver_display`;
   prompt enforces verbatim use. Generate `driver_names.yaml` from the
   client CSV with `.venv\Scripts\python agentcore-be\scripts\convert_driver_names.py`.
2. **Weight-points severity model** — client's 1/2/4/6/8/12 weight table
   replaces 1–5 severity. Use `get_severity_weights` for the full table.
3. **Hebrew / RTL auto-detect** — responses switch language based on the
   query; UI and API both sanitize HTML via `bleach` (allowlist: `<div dir="rtl">`, `<br>`).
4. **Recommendations-scope guardrail** — server-side post-filter drops
   infrastructure / weather / procurement / regulatory bullets.
5. **Multidimensional silent insights** — new tools
   `get_driver_time_profile`, `get_driver_location_profile`,
   `get_driver_violation_profile`, `get_driver_combined_anomalies`; location
   output is city-only for end users.

### Local smoke test (no AWS required)

```powershell
.venv\Scripts\python validation\smoke_phase1.py
```

Expected: `Overall: PASS (36/36)`.

## License

Proprietary -- All rights reserved
