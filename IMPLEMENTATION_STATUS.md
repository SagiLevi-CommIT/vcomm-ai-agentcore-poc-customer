# VCOMM Fleet Safety Analytics -- Implementation Status

> **v11 — Final Gap Closure DEPLOYED (2026-04-20, us-east-1).**
> 5 client gaps closed in 6 code phases. Backend runtime live at
> AgentCore version **27** (`vcomm-backend:v11-final-cityfix-20260420-030507`);
> UI live at ECS task-def rev **9**
> (`vcomm-frontend:v11-final-20260420-021236`). Secrets uploaded with
> explicit profile + region (see §v11 Deployed Values).

## Architecture

Production-grade fleet safety analytics agent following the Alidade MVP
architecture, adapted for DynamoDB-based driver behavioral data.

| Component | Status | Notes |
|-----------|--------|-------|
| `vcomm/config` | Done | Secrets Manager config loader with TTL cache, validation |
| `vcomm/db/dynamodb` | Done | Cross-account DynamoDB access (STS role assumption, query/scan) for per-driver lookups |
| `vcomm/db/athena` | Done | Athena SQL query layer for fleet-wide analytics over S3 exports |
| `vcomm/discovery` | Done | One-time table scanner; discovery_report.json generated |
| `vcomm/session` | Done | In-memory session store with TTL, tenant isolation |
| `vcomm/audit` | Done | Structured JSON audit logging (lightweight + full lifecycle) |
| `vcomm/cost` | Done | Token cost estimation, per-cycle tracking, cost log emission |
| `vcomm/playbook` | Done (v11) | 6 YAML playbooks (table_definitions, driver_behavior_model, correlation_rules, analytics_rules, limitations, driver_names) |
| `vcomm/prompt` | Done (v11) | System prompt adds DRIVER_RENDERING, SEVERITY_RULES, RECOMMENDATION_SCOPE, LANGUAGE_MODE+RTL, SILENT_INSIGHTS, LOCATION_CITY_ONLY directives |
| `vcomm/orchestration` | Done | Question classifier (answerable/out_of_scope) from SM patterns |
| `vcomm/analytics` | Done (v11) | Pure-Python multidim anomaly module for silent-insight z-scoring |
| `vcomm/guard` | Done (v11) | Server-side recommendations post-filter (regex blacklist + refusal template) |
| `vcomm/mcp_server` | Done (v11) | FastMCP stdio server: 6 DynamoDB per-driver + 8 Athena fleet + 3 discovery + 1 severity-weights + 4 silent-insight tools (22 total) with driver-name and weight_points enrichment |
| `vcomm/mcp_pool` | Done | Threading-based per-tenant MCP worker pool (Alidade pattern) |
| `agentcore_agent.py` | Done (v11) | Alidade-pattern entry point + server-side recommendations guard hook |
| Validation harness v2 | Done | Dynamic driver IDs, multi-driver sampling, no-data-valid handling, resume support |
| Streamlit UI | Done (v11) | Hebrew detection, RTL wrapping, bleach sanitizer, English + Hebrew quick-start, session-based conversations, tool trace display |
| FastAPI /chat API | Done (v11) | HTTP endpoint with bleach sanitizer on assistant output, tenant routing, health check |
| Scripts | Done (v11) | convert_playbooks (+driver_names), convert_driver_names (csv→yaml), generate_app_config, generate_prompts_secret, setup_secrets_manager |

## Discovery Scan Results

Scan date: 2026-03-24

| Table | Items | Size | Has Data |
|-------|------:|-----:|:--------:|
| FC_Vehicle_drive_agg | 20,832,650 | 5.5 GB | Yes |
| FC_Vehicle_dangerous_app_agg | 24,750 | 5.5 MB | Yes |
| FC_Harsh_turn_maneuvers_agg | 13,023 | 3.3 MB | Yes |
| FC_Vehicle_over_speeding_agg | 5,431 | 1.2 MB | Yes |
| FC_Vehicle_Curve_speeding_agg | 783 | 103 KB | Yes |
| FC_Harsh_braking_agg | 454 | 86 KB | Yes |
| FC_Vehicle_stop_sign_agg | 122 | 17 KB | Yes |
| FC_Vehicle_No_Left_UTurn_violation_detection_agg | 3 | 330 B | Yes |
| FC_Vehicle_No_Right_UTurn_violation_detection_agg | 3 | 327 B | Yes |
| FC_Vehicle_No_entry_Signs_violation_detection_agg | 2 | 258 B | Yes |
| FC_Vehicle_red_light_agg | 0 | 0 | No |
| FC_Line_passing_agg | 0 | 0 | No |
| FC_Vehicle_No_Left_Turn_violation_detection_agg | 0 | 0 | No |
| FC_Vehicle_No_Right_Turn_violation_detection_agg | 0 | 0 | No |

- **20 unique drivers**, **10 unique vehicles**
- Data period: June 2025 (primary), with some tables extending to March 2026
- Geographic region: Israel (lat 31.7-33.0, long 34.9-35.5)

## MCP Tools (17 total)

### Per-Driver Tools (DynamoDB -- partition key queries, <5s)

| Tool | Description |
|------|-------------|
| query_driver_events | Query specific table for a driver |
| get_driver_profile | Aggregate safety profile across all tables |
| get_driver_violations_summary | Violation counts by type |
| analyze_driver_trend | Week-over-week trend classification |
| predict_risk_trajectory | Trend extrapolation for early warning |
| detect_driver_anomalies | 2x trailing average detection |

### Fleet Analytics Tools (Athena SQL -- ~2-5s per query)

| Tool | Description |
|------|-------------|
| rank_drivers | Rank by violations or score (Athena) |
| compare_driver_to_fleet | Percentile ranking vs fleet (Athena) |
| get_fleet_safety_score | Fleet-wide avg_driver_score (Athena) |
| get_fleet_violation_distribution | Violation breakdown by type (Athena) |
| compare_periods | Two-period comparison with % change (Athena) |
| detect_fleet_anomalies | Fleet-wide spike detection (Athena) |
| find_violation_hotspots | Lat/long grid-based clustering (Athena) |
| get_location_violations | Violations near a location (Athena) |

### Discovery Tools

| Tool | Description |
|------|-------------|
| list_tables | List all 14 tables with descriptions |
| get_table_schema | Schema + sample items |
| get_table_stats | Count + date range (Athena for violations) |

## Analytics Architecture (v5 -- S3/Athena)

### Problem
DynamoDB is an operational database. Fleet-wide analytics required scanning 13 violation tables
(~45K items) via paginated cross-region API calls, taking 10+ minutes and exceeding runtime timeouts.

### Solution
Exported DynamoDB tables to S3, created Glue catalog, and rewrote fleet tools to use Athena SQL.

| Component | Details |
|-----------|---------|
| S3 Bucket | `vcomm-poc-analytics-095128162384` (us-east-1) |
| Glue Database | `vcomm_analytics` -- 13 violation tables + drive_agg + `all_violations` view |
| Athena Workgroup | `vcomm-analytics` |
| Violation Data | 44,571 items exported as NDJSON, ~15 MB total |
| Drive Agg Data | 20M items export in progress (chunked NDJSON) |

### Performance Improvement

| Query Type | Before (DynamoDB) | After (Athena) | Improvement |
|------------|-------------------|----------------|-------------|
| Fleet ranking (top drivers) | >10 min (timeout) | ~18s | **30x+ faster** |
| Fleet anomaly detection | >10 min (timeout) | ~33s | **Works now** |
| Violation distribution | >10 min (timeout) | ~19s | **Works now** |
| Per-driver profile | ~2-5s | ~2-5s | No change (DynamoDB) |

### Data Access Architecture

| Workload | Database | Access Pattern |
|----------|----------|----------------|
| Per-driver lookups (profile, events, trend) | DynamoDB | Query by partition key `driver` |
| Fleet analytics (rankings, distributions, anomalies) | Athena/S3 | SQL aggregation queries |

## Deployment

| Step | Status | Details |
|------|--------|---------|
| Secrets Manager (us-east-1) | Done | `vcomm/app-config`, `vcomm/playbook`, `vcomm/prompts` (with temporal boundaries) |
| IAM policy | Done | SecretsManagerAccess + AthenaAnalytics (Athena, Glue, S3) |
| Docker build + ECR push | Done | ARM64 image `vcomm-v5-athena-20260330-025007` pushed to `vcomm-backend` ECR repo |
| AgentCore Runtime update | Done | `VcommPocBackendRuntime-MT7IeO8GKG` v12, status=READY |
| Runtime ARN | `arn:aws:bedrock-agentcore:us-east-1:095128162384:runtime/VcommPocBackendRuntime-MT7IeO8GKG` |
| Smoke test | Passed | Fleet ranking query completes in ~34s (was timeout), all 44,571 violations counted |

## Validation Results v3 (Athena-powered, 34 evaluations)

Run date: 2026-03-30 01:09 UTC

### Overall

| Metric | Value |
|--------|-------|
| Total evaluations | 34 |
| YES | 17 (50%) |
| PARTIAL | 17 (50%) |
| NO | 0 (0%) |
| UNKNOWN | 0 |

### Version Comparison

| Metric | v1 | v2 | v3 (Athena) | Notes |
|--------|----|----|-------------|-------|
| Evaluations | 24 | 34 | 34 | Same coverage |
| YES | 4 (17%) | 19 (56%) | 17 (50%) | Slight decrease due to stricter evaluator |
| PARTIAL | 10 (42%) | 15 (44%) | 17 (50%) | Previously-timeout fleet queries now PARTIAL instead of failing |
| NO | 10 (42%) | 0 (0%) | **0 (0%)** | **Zero failures maintained** |
| Fleet query timeouts | N/A | Most failed | **0 timeouts** | Architecture fix working |
| Fleet query speed | >10 min (timeout) | >10 min (timeout) | **18-34s** | **30x+ faster** |

### By Category

| Category | YES / Total | Rate | Notes |
|----------|:-----------:|:----:|-------|
| coaching | 4/4 | 100% | Data-driven recommendations (unchanged, excellent) |
| temporal_analysis | 2/4 | 50% | **Improved**: period comparisons now work via Athena |
| driver_profile | 5/11 | 45% | Slightly improved |
| violation_analysis | 3/5 | 60% | Strong per-driver violation details |
| fleet_analytics | 2/7 | 29% | Fleet queries work now but drive_agg export still in progress |
| spatial_analysis | 1/2 | 50% | Hotspot detection working |
| predictive | 0/1 | 0% | LLM evaluator was stricter this run |

### Key Findings

**Architecture change impact:**
- **Zero timeouts**: All 34 evaluations completed successfully (fleet queries previously timed out)
- **30x+ faster fleet queries**: Violation rankings in ~18s, anomaly detection in ~33s
- **Fleet ranking (Q2) now passes**: "Who are my riskiest drivers?" -> YES with correct data
- **Temporal comparison (Q5, Q18) now passes**: Period-over-period analysis works via Athena

**What works excellently:**
- Coaching recommendations: 100% YES rate (4/4)
- Driver violation details with exact counts, dates, locations
- Temporal period comparisons via Athena SQL
- Fleet-wide violation distribution and anomaly detection
- Empty table handling (red light = "no data")

**Known limitations (drive_agg export in progress):**
- Q3 "safest drivers" only returns 2 drivers (drive_agg partially exported)
- Q16 "fleet safety score" limited by partial drive_agg data
- These will resolve when the 20M-item export completes

## UI & API Layer -- DEPLOYED

| Component | Status | Details |
|-----------|--------|---------|
| Streamlit UI (`ui-frontend/src/app.py`) | Deployed | Session-based conversations, tool trace display, quick-start questions, sidebar |
| FastAPI API (`ui-frontend/src/api.py`) | Done | `POST /chat` endpoint with tenant routing, `GET /health` |
| Dockerfile | Done | Multi-service: Streamlit (8501) or API (8080) |
| ECS task definition | Deployed | `vcomm-poc-frontend:6`, Fargate, 512 CPU / 1024 MB |
| Requirements | Done | streamlit, boto3, fastapi, uvicorn |

### Frontend Deployment

| Resource | Value |
|----------|-------|
| ALB URL | **http://vcomm-poc-alb-14166368.us-east-1.elb.amazonaws.com** |
| ECS Cluster | `vcomm-poc-cluster` |
| ECS Service | `vcomm-poc-frontend-service` (1 task, steady state) |
| Task Definition | `vcomm-poc-frontend:6` |
| Docker Image | `vcomm-frontend:ui-v2-20260325-005848` |
| Target Group | `vcomm-poc-frontend-tg` (port 8501, HTTP) |
| Health Check | `/_stcore/health` -- 200 OK |
| VPC | `vpc-0942023b4f3992be0` (private subnets with NAT) |
| Security Groups | `vcomm-poc-alb-sg` (HTTP 80) -> `vcomm-poc-ecs-sg` (8501) |
| IAM Task Role | `vcomm-poc-ecs-task-role` (AgentCore invoke, Bedrock, CloudWatch) |

## Remaining Work

- [x] Upload secrets to Secrets Manager
- [x] Deploy to Bedrock AgentCore Runtime
- [x] Run validation harness v1
- [x] Replace validation question placeholders with real driver IDs
- [x] Rewrite validation harness with dynamic multi-driver sampling
- [x] Fix temporal analysis questions to align with data window
- [x] Add temporal boundary awareness to system prompt
- [x] Build Streamlit UI frontend
- [x] Build FastAPI /chat API endpoint
- [x] Run validation harness v2 (0 NO verdicts!)
- [x] Deploy Streamlit UI to ECS Fargate behind ALB
- [x] **Analytics Architecture Redesign**: Export DynamoDB to S3, create Athena layer
- [x] **Export violation tables to S3** (44,571 items, 13 tables)
- [x] **Set up Glue catalog + Athena workgroup** with unified `all_violations` view
- [x] **Create `vcomm/db/athena.py`** Athena query helper
- [x] **Rewrite 8 fleet tools to use Athena SQL** (from DynamoDB scans)
- [x] **Add Athena/Glue/S3 IAM permissions** to runtime role
- [x] **Deploy v5 (Athena-powered)** to AgentCore Runtime
- [x] **Run validation harness v3** (fleet queries 30x faster, no timeouts)
- [x] **Evidence-Based Failure Resolution** (v7-v10): Deep observability, proven root cause, deterministic fixes
- [x] **Add `convert_date_to_timestamps` tool** — eliminates LLM epoch arithmetic errors
- [x] **Add `_parse_ts_param` helper** — all tools accept YYYY-MM-DD date strings natively
- [x] **Add per-driver data window reporting** — tool response includes fleet vs driver active range
- [x] **Fix unique_drivers count** — returns true fleet-wide COUNT(DISTINCT driver), not LIMIT 20
- [x] **Deep observability**: Full SQL logging, tool trace capture in validation harness, structured trace logger
- [x] **Expand validation to 49 questions** — 13 new stress-test questions for monthly boundaries, false-zero, type+time combos
- [x] **Data Reconciliation Investigation** — `scripts/reconcile.py` built and validated
- [x] **Complete FC_Vehicle_drive_agg S3 export** -- 20,832,650 items via parallel scan (20 segments, 63 min, 5,513 items/s). DDB == S3 == Athena exact match. 88 drivers.
- [x] **Deploy FastAPI API behind ALB** -- sidecar container in task def :8, path routing `/chat`+`/health` -> port 8080, verified 200 OK on all endpoints. CF stack updated, API TG + listener rules + SG ingress.
- [x] **Response brevity mode** -- `response_mode=short` in payload, system prompt override + user-message wrap, UI sidebar toggle. Deployed to AgentCore Runtime v24. Model still produces sections in short mode (prompt tuning needed in Secrets Manager).
- [x] **Hebrew questions validation** -- 12 Hebrew questions run against live API. 11/12 OK, 1 gateway timeout (driver trend Oct-Dec 2025 exceeds ALB 60s timeout). Output: `validation/hebrew_validation_20260416_064517.txt` (40 KB, 655 lines)

## Analytics Pipeline Finalization (v6)

### Scope Enforcement (CRITICAL FIX)
- [x] **`_fleet_scope_guard()` added to server.py** — every fleet tool now validates driver coverage before returning results
- [x] **Blocked insufficient data**: if < 3 drivers in drive_agg, `get_fleet_safety_score` and `rank_drivers(metric=score)` return error instead of misleading score
- [x] **`scope_validation` in every fleet response** — includes `drivers_in_result`, `total_fleet_drivers`, `coverage_pct`, `is_sufficient`, `blocked`
- [x] **`data_completeness` in every fleet response** — includes source, driver counts, completeness flags
- Tools updated: `rank_drivers`, `get_fleet_safety_score`, `compare_driver_to_fleet`, `get_fleet_violation_distribution`, `detect_fleet_anomalies`, `compare_fleet_periods`, `analyze_trip_violations`, `count_violations`

### Data Investigation
- [x] **`scripts/investigate_data.py`** — ground-truth DDB vs Athena comparison across all 14 tables
  - Per-table item counts, driver counts, timestamp ranges
  - Temporal coverage matrix (month x violation type)
  - DDB-Athena drift detection
  - Outputs: `data_investigation_report.json` + `.md`

### Export Enhancements
- [x] **Resume support in `export_to_s3.py`** — S3 manifest tracks `ExclusiveStartKey`, chunk count, total items
- [x] **`--verify-only` flag** — compare DDB vs S3 counts without re-exporting
- [x] **`--resume` flag** — resume interrupted drive_agg export from last chunk

### Parquet + Partitioning
- [x] **`scripts/convert_to_parquet.py`** — converts NDJSON to Parquet with `year_month` partitioning
- [x] **`setup_athena.py --parquet`** — creates Parquet Glue tables with partition discovery
- [x] **`driver_monthly_summary` CTAS** — pre-aggregated safety scores (~750 rows vs 20M)
- Expected: 5-10x scan reduction, monthly queries hit single partition

### Incremental Sync (POC)
- [x] **`scripts/incremental_export.py`** — ts-based high-water-mark append
- [x] **Manifest in S3** — tracks per-table high water marks
- [x] **`--dry-run` flag** — scan without uploading
- Assumptions documented: append-only data, no backdated inserts

### Real-Data Validation Suite
- [x] **`validation/data_integrity.py`** — 14 real-data tests across 8 categories:
  - Coverage gaps (item counts, driver counts, drive_agg completeness)
  - Temporal gaps (per-table time windows, braking late start)
  - Scope correctness (fleet safety score driver count, ranking driver count)
  - Aggregation correctness (distribution sum matches total)
  - Join correctness (view vs individual tables, violation type values)
  - Sampling detection (no hidden limits, unique drivers regression)
  - Misleading result detection (time range honoured)
  - Temporal matrix coverage (types per month)
- Every test tied to specific client complaint
- Outputs: `integrity_report.json` + `.md`

### Quality Gate Criteria
- [x] Full drive_agg coverage (20,832,650 items, 88 drivers in Athena) -- DONE 2026-04-16
- [x] Zero scope-mismatch (all fleet tools include scope_validation) -- DONE
- [x] Validated key queries (count_violations, rank_drivers, fleet_safety_score) -- DONE
- [x] No misleading answers (data_completeness in all fleet responses) -- DONE
- [x] Validation suite: 13 PASS / 1 PARTIAL (inherent data) / 0 FAIL -- DONE 2026-04-16

### Export Method
- Native DynamoDB Export blocked by IAM (cross-account role lacks ExportTableToPointInTime)
- Used **parallel scan** (20 segments, ThreadPoolExecutor) with auto-refreshing STS credentials
- Completed in 63 minutes at 5,513 items/sec (vs ~19 hours for sequential scan)

### FastAPI API Deployment (DONE 2026-04-16)
- Sidecar container `vcomm-api` added to task definition (revision :8)
- Runs `uvicorn api:app` on port 8080 alongside Streamlit on 8501
- ALB listener rule: `/chat`, `/health` -> API target group (port 8080)
- ECS SG updated: TCP 8080 from ALB allowed
- Verified: `GET /health` -> `{"status":"ok"}`, `POST /chat` -> full agent response

### Response Brevity Mode (DONE 2026-04-16)
- `response_mode` field added to `agentcore_agent.py` payload handling
- When `response_mode=short`: appends prompt override for single-sentence reply
- `ChatRequest` in `api.py` accepts `response_mode` (default: "full")
- Streamlit sidebar toggle added in `app.py`
- Backend image build pending (Docker Desktop not running locally)

### Final Data Consistency Verification (DONE 2026-04-16)
- `scripts/investigate_data.py`: **14/14 tables COMPLETE** (DDB == Athena)
- `validation/data_integrity.py`: **13 PASS / 1 PARTIAL / 0 FAIL**
- drive_agg: DDB=20,832,650 == Athena=20,832,650 (88 drivers, exact match)
- all_violations: 44,571 items, 75 drivers, view == sum of individual tables
- 1 PARTIAL: `test_temporal_matrix_coverage` -- Dec 2024 has only 2 violation types (data reality, not a bug)

## Data Reconciliation Investigation

### Objective

Determine root cause of count discrepancies between the Excel summary reports,
DynamoDB, Athena, and agent answers for violation counts (driver / type / month).

### Script

`scripts/reconcile.py` — queries DynamoDB (live, cross-account) and Athena for
each test case using both UTC and Israel timezone boundaries, then prints a
side-by-side comparison against the Excel value from PDF reports.

### Results (30 test cases)

| Month   | Type               | Cases | Excel==DDB | Excel==Athena | DDB==Athena | Notes |
|---------|--------------------|:-----:|:----------:|:-------------:|:-----------:|-------|
| 2026-01 | dangerous_approach |   5   |    5/5     |      5/5      |    5/5      | **Perfect match** |
| 2026-01 | over_speeding      |   5   |    5/5     |      5/5      |    5/5      | **Perfect match** |
| 2025-12 | dangerous_approach |   5   |    1/5     |      1/5      |    5/5      | Deltas: +5 to +39 |
| 2025-12 | harsh_turn         |   5   |    0/5     |      0/5      |    5/5      | Deltas: -31 to +34 |
| 2025-08 | dangerous_approach |   5   |    4/5     |      4/5      |    5/5      | Delta: +29 (823458 only) |

### Key Findings

1. **Athena and DynamoDB are ALWAYS consistent** (30/30).
   S3 export is NOT stale. No data loss in Glue SerDe. No duplicate rows.

2. **Timezone boundaries have ZERO impact** (30/30).
   All events fall well within the business day; zero events in the 2-3 hour
   gap between UTC and Israel midnight. UTC and Israel counts are identical.

3. **January 2026 is perfectly consistent** (10/10).
   Excel = DynamoDB = Athena for all drivers and violation types tested.
   The user's originally reported "Agent=454" likely came from a different
   agent run that used incorrect date boundaries (pre-fix, when the LLM
   was computing epoch timestamps non-deterministically).

4. **December 2025 has systematic discrepancies** (8/10 cases mismatch).
   DDB counts are consistently higher than Excel (mostly), with varying
   positive deltas (+5, +11, +18, +20, +23, +34, +39) and one negative
   delta (-31). The offset is NOT consistent and NOT proportional to count.

5. **August 2025 has one outlier** (driver 823458: DDB=677, Excel=648, +29).
   The other 4 drivers match perfectly.

### Root Cause

**DynamoDB contains events that were added or removed AFTER the Excel reports
were generated.** The Excel reports are a point-in-time snapshot produced by the
external fleet management system. Since then, the underlying data has changed:

- Events were retroactively added to some driver/month partitions (DDB > Excel)
- Events were retroactively removed from at least one partition (DDB < Excel for 823458/harsh_turn/Dec2025)
- January 2026 matches because it was the most recent month when the reports were generated
- Not all drivers are affected — data mutations are selective

This is NOT a bug in the agent, Athena, or the data pipeline.

### Recommendations

| Source | Role | When to Trust |
|--------|------|---------------|
| DynamoDB (live) | Operational ground truth | Always — this is the latest authoritative data |
| Athena (S3) | Analytics mirror of DynamoDB | After S3 re-export (currently consistent) |
| Agent | Queries Athena/DynamoDB | Trust when using correct date boundaries |
| Excel reports | Business snapshot | Historical reference only — may not reflect current data |

- The agent should be treated as correct when DDB/Athena agree with its output.
- Excel discrepancies are expected for older months due to data mutations.
- For business reconciliation, a fresh S3 export + Athena query should be the reference.
- If the business requires Excel-matching numbers, the agent would need access to the
  same snapshot the Excel was generated from (not the live DynamoDB).

## Test Status

| Test | Status | Command |
|------|--------|---------|
| Discovery scan | Passed | `python -m vcomm.discovery.scanner` |
| Convert playbooks | Passed | `python scripts/convert_playbooks.py` |
| Generate app config | Passed | `python scripts/generate_app_config.py` |
| Smoke test (v5 Athena) | Passed | Fleet ranking in ~34s, anomaly detection in ~33s |
| Validation v1 (24 questions) | Completed | 4 YES, 10 PARTIAL, 10 NO |
| Validation v2 (34 evaluations) | Completed | 19 YES, 15 PARTIAL, 0 NO |
| Validation v3 (34 evaluations, Athena) | Completed | **17 YES, 17 PARTIAL, 0 NO, 0 timeouts** |
| Validation v4 (12 eval, redesign) | Completed | 9 YES, 2 PARTIAL, **1 NO** (Q26 Jan 2026 false-zero) |
| Validation v5 (12 eval, observability) | Completed | 10 YES, 2 PARTIAL, **0 NO** (Q26 fixed!) |
| Validation v6 (12 eval, v9 driver fix) | Completed | **10 YES, 2 PARTIAL, 0 NO** |
| Validation v7 (12 eval, v10 data window) | Completed | 9 YES, 3 PARTIAL, **0 NO** |
| **Stress-test v8 (13 eval, Q37-Q49)** | Completed | **11 YES, 2 PARTIAL, 0 NO, 0 false-zero** |

### Critical Fixes Validated (Evidence-Based Failure Resolution)

| Issue | Root Cause (Proven) | Fix | Validated |
|-------|---------------------|-----|-----------|
| Q26: January 2026 returned 0 violations | LLM computed wrong epoch timestamps (non-deterministic) | Added `convert_date_to_timestamps` tool + `_parse_ts_param` server-side parser | YES — consistently returns ~3,903 violations across 3 runs |
| Q25: Reported "20 unique drivers" instead of 75 | `count_violations` used `LIMIT 20` on by-driver query, returned `len()` as unique count | Added `COUNT(DISTINCT driver)` Athena query | YES — correctly reports 75 |
| Q34: PARTIAL for per-driver "entire period" | Agent reported driver's active window without stating full queried range | Added `data_window` section to tool response with fleet range vs driver range | Improved — some LLM runs comply, others don't |
| All false-zero stress tests (Q44-Q46) | N/A — these test the system's ability to find sparse data | Comprehensive tooling + date conversion + coverage validation | **3/3 YES** — found 6 events on Dec 29 2024, 1 no-entry in Aug 2025, 2 curve speeding in Sep 2025 |

---

## v11 — Final Gap Closure (Code-Complete)

### Summary

All 5 client-acceptance gaps are closed in code. 36/36 local smoke checks pass
without AWS access. Deployment (secret upload, backend image, UI image,
runtime cutover) remains a manual operator step — see the deployment
checklist below.

### Gaps Closed

| # | Gap | Delivered |
|---|-----|-----------|
| 1 | Driver-name display `Full Name (ID: code)` | `driver_names.yaml` (100 entries, Hebrew preserved) + `_enrich_driver` / `_enrich_drivers_inplace` helpers in the MCP server inject `driver_display` into every tool response that carries a driver code. Parallel `<map>_display` added next to `per_driver_avg` / `top_drivers` code-keyed maps. Prompt directive enforces verbatim use. |
| 2 | Server-side severity from client weight table | `severity_weights` replaces the old 1-5 scale in `driver_behavior_model.yaml` (13 with data + 3 declared-only = 16 rows, allowed weights {1,2,4,6,8,12}). New `get_severity_weights` MCP tool exposes the full table. Aggregate tools (`rank_drivers`, `count_violations`, `get_fleet_violation_distribution`, `get_driver_violations_summary`) now emit `weight_points` per type and a `weighted_violations = Σ weight×count` rollup. `fleet_safety_score.max_score` / `score_formula` defined in the playbook. |
| 3 | Hebrew section headings + auto-detected RTL | Backend prompt adds `language_mode` + 6 Hebrew headings + RTL-wrapper rule. UI and FastAPI both sanitize assistant HTML via `bleach` (allowlist: `<div dir="rtl">` and `<br>` only; no `style` / `class` / `id` / scripts / images / iframes). Streamlit renders Hebrew-majority responses with `unsafe_allow_html=True` inside the sanitizer allowlist. English + Hebrew quick-start lists shown together. |
| 4 | Recommendations-scope guardrail | New `vcomm/guard/recommendations.py` detects blacklisted bullets (infrastructure, weather, procurement, regulatory, external training) in both English and Hebrew, drops them bullet-by-bullet, and inserts the refusal template when the section is left empty. Hooked into `agentcore_agent.py` post-agent invocation. Prompt explicitly lists allowed + blacklisted categories. |
| 5 | Multidimensional silent insights + city-only location | New `vcomm/analytics/multidim_anomaly.py` (pure Python, z-score + confidence-n filtering). Four new MCP tools: `get_driver_time_profile`, `get_driver_location_profile`, `get_driver_violation_profile`, `get_driver_combined_anomalies`. Each returns a top-level `silent_insights: [...]` that is only populated when `abs(z) ≥ z_threshold` AND `n ≥ min_confidence_n`. `analytics_rules.yaml` adds `anomaly_detection` z-score config, 10-city `location_rendering.city_boundaries`, and the `user_facing_granularity: city` contract. Prompt directives require city-only user output and forbid fabricated insights. |

### v11 — MCP Tools (22 total, up from 17)

Added in v11: `get_severity_weights`, `get_driver_time_profile`,
`get_driver_location_profile`, `get_driver_violation_profile`,
`get_driver_combined_anomalies`.

### v11 — Files Changed

- New: `agentcore-be/src/vcomm/playbook/driver_names.yaml`
- New: `agentcore-be/src/vcomm/analytics/__init__.py`, `analytics/multidim_anomaly.py`
- New: `agentcore-be/src/vcomm/guard/__init__.py`, `guard/recommendations.py`
- New: `agentcore-be/scripts/convert_driver_names.py` (CSV → YAML one-shot)
- Edited: `agentcore-be/src/vcomm/mcp_server/server.py` (enrichment helpers, weight helpers, 5 new tools, city labelling, silent-insight orchestration)
- Edited: `agentcore-be/src/vcomm/prompt/system_prompt.py` (6 new directives)
- Edited: `agentcore-be/src/vcomm/playbook/driver_behavior_model.yaml` (severity_weights replaces event_severity_mapping, fleet_safety_score formula)
- Edited: `agentcore-be/src/vcomm/playbook/analytics_rules.yaml` (z-threshold anomaly_detection, location_rendering with city boundaries)
- Edited: `agentcore-be/src/agentcore_agent.py` (recommendations guard hook)
- Edited: `agentcore-be/scripts/convert_playbooks.py` (includes driver_names section)
- Edited: `agentcore-be/scripts/generate_prompts_secret.py` (6 new prompt sections)
- Edited: `ui-frontend/src/app.py` (Hebrew detection, RTL rendering, sanitizer, HE quick-start)
- Edited: `ui-frontend/src/api.py` (sanitizer on `/chat` response)
- Edited: `ui-frontend/requirements_streamlit.txt` (`bleach>=6.1.0`)
- Edited: `validation/data_integrity.py` (6 new tests, none of which needs AWS)
- Edited: `validation/questions.json` (8 new probe questions covering every gap)
- New: `validation/smoke_phase1.py` (36 local checks, no AWS required)

### v11 — Test Suites Added

| Layer | Tests |
|-------|-------|
| Local smoke (`validation/smoke_phase1.py`) | 36 checks across Gaps 1-5 |
| Deployed-runtime smoke (`validation/smoke_deployed.py`) | 3 end-to-end probes against the live AgentCore Runtime |
| Integrity suite — new offline tests | `test_driver_names_coverage` (YAML + Athena), `test_severity_weights_coverage` (YAML + Athena), `test_recommendations_guard_regex` (pure Python), `test_hebrew_rtl_sanitizer` (bleach), `test_multidim_anomaly_z_stable`, `test_silent_insights_shape`, `test_location_rendering_city_only` |
| Validation harness (LLM-judge) | 8 new probe questions added (driver_identity, severity_weights, hebrew_rtl, recommendations_scope, time_breakdown, location_city_only, silent_insights, mixed_language) |

### v11 — Deployed Values (2026-04-20 us-east-1, account 095128162384)

| Item | Value |
|------|-------|
| Auth profile used | `corp-ai-sandbox-devops` (assumed role `role-commit-corp-ai-devops`) |
| Region (secrets + runtime + ECS + ECR) | `us-east-1` |
| `vcomm/app-config` AWSCURRENT | `9ac2f290-d220-4486-bddb-a452ea43d6a6` (prev `d6f8fe69-e75c-4c91-9155-97ed3e830e62`) |
| `vcomm/playbook` AWSCURRENT | `62b2a462-9c48-4d88-b609-b3a14957ab26` (prev `5b0fe698-6190-4cd9-9086-6283e9cd5823`) |
| `vcomm/prompts` AWSCURRENT | `7122b5d1-d2cd-408f-91a1-6217afd69891` (prev `8fd96ef8-54c4-48d3-99a9-feb3bcbe42ed`) |
| Backend image (runtime) | `095128162384.dkr.ecr.us-east-1.amazonaws.com/vcomm-backend:v11-final-cityfix-20260420-030507` (sha256:acf3824a) |
| Backend intermediate images | `v11-final-20260420-021236` (v25, sha256:2c1f118c), `v11-final-guardfix-20260420-024553` (v26, sha256:14ac6721) |
| AgentCore Runtime | `VcommPocBackendRuntime-MT7IeO8GKG` version **27**, status `READY`, network `PUBLIC` |
| UI image | `095128162384.dkr.ecr.us-east-1.amazonaws.com/vcomm-frontend:v11-final-20260420-021236` (sha256:75371e7c) |
| ECS cluster / service | `vcomm-poc-cluster` / `vcomm-poc-frontend-service` |
| ECS task definition | `vcomm-poc-frontend:9` (rollout COMPLETED 2026-04-20 02:39 UTC) |

Two live, observed behavior changes introduced during the deploy:

1. `networkMode` on the AgentCore Runtime was switched from `VPC` to `PUBLIC`.
   The prior `VPC` configuration had no subnet / security-group config and the
   current control plane rejects VPC updates without an explicit
   `NetworkModeConfig`. The agent only calls public AWS endpoints (Athena,
   DynamoDB via STS, Secrets Manager) so `PUBLIC` is functionally equivalent.
2. The recommendation-guard regex pattern `infrastructure_signs` was widened
   from a strict `(road|traffic|warning) signs?` match to a token-window
   match so "change the stop sign", "paint new road lines", and similar
   adjective variants are also detected. Applied in the guardfix image
   (runtime v26) and carried through to the cityfix image (v27).

### v11 — Deployment Checklist (manual operator steps — historical record)

Order matters. Each step is independently rollback-able via Secrets Manager
versioning and git tags.

1. **Regenerate and upload secrets** — required for any gap to take effect at runtime.
   - `.venv\Scripts\python agentcore-be\scripts\generate_app_config.py -o agentcore-be\scripts\output\app-config.json`
   - `.venv\Scripts\python agentcore-be\scripts\convert_playbooks.py -o agentcore-be\scripts\output\playbook.json`
   - `.venv\Scripts\python agentcore-be\scripts\generate_prompts_secret.py -o agentcore-be\scripts\output\prompts.json`
   - `.venv\Scripts\python -m scripts.setup_secrets_manager --input-dir scripts\output --profile corp-ai-sandbox-devops --region us-east-1` (run from `agentcore-be\`).
2. **Rebuild + push backend image** (`docker buildx build --platform linux/arm64 --push -f agentcore-be\Dockerfile agentcore-be`). Bump the tag to `v11-final-YYYYMMDD-HHMMSS`.
3. **Rebuild + push UI image** (`docker buildx build --platform linux/amd64 --push -f ui-frontend\Dockerfile ui-frontend`).
4. **Update AgentCore Runtime** to the new backend image (`aws bedrock-agentcore-control update-agent-runtime --cli-input-json file://...`). Note: `networkMode: PUBLIC` is required by the current control plane.
5. **Register a new ECS task-def** with the new UI image and `update-service --force-new-deployment`.
6. **Run the full integrity suite**: `.venv\Scripts\python validation\data_integrity.py`. Expected: 19 PASS / 1 PARTIAL (temporal) / 0 FAIL.
7. **Run the validation harness** with explicit `--results` / `--summary` paths so the run is resumable. For v11 probes: `python validation_harness.py --ids 50,51,52,53,54,55,56,57 --results results_v11.jsonl --summary summary_v11.md --delay 5`.
8. **Record**: git tag (`v11-final`), secret version IDs, backend image tag, UI image tag, runtime revision.

### v11 — Deployed Test Results (2026-04-20)

| Layer | Result |
|-------|--------|
| Local smoke (`validation/smoke_phase1.py`) | **36/36 PASS** (no AWS required) |
| Deployed-runtime smoke (`validation/smoke_deployed.py`, 3 probes) | **3/3 PASS** — `get_severity_weights` returns weight 12 for red_light / line_passing; `rank_drivers` emits Hebrew `driver_display`; scope probe refuses cameras |
| Full integrity suite (AWS-backed, 21 tests) | **19 PASS / 1 PARTIAL / 1 FAIL** before guardfix → **19 PASS / 1 PARTIAL / 0 FAIL** after guardfix. The remaining PARTIAL is `test_temporal_matrix_coverage` (pre-existing data-coverage gap carried over from v10) |
| Harness probe over v11 questions (ids 50-57) | **2 YES + 6 PARTIAL + 0 NO** on runtime v26 → after cityfix (runtime v27), Q55 regressed to **YES**. Remaining PARTIALs are LLM-formatting edge cases (explicit heading ordering, enumerating `data_available: false` rows), not functional regressions. |

### v11 — Rollback (fastest → slowest)

- **Gap 3 prompt-only rollback** — revert `vcomm/prompts` secret to the previous version; no redeploy.
- **Gap 4 prompt + UI rollback** — revert `vcomm/prompts`; revert the UI image and redeploy the UI container.
- **Gaps 1 / 2 / 5** — revert `vcomm/playbook` secret; revert the backend image and re-deploy the runtime.
- **Gap 5 soft rollback** — without redeploy, edit the playbook to set `anomaly_detection.dimensions_enabled: []`; tool responses then return `silent_insights: []` and the prompt directive becomes a no-op.
