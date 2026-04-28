# VCOMM Fleet Safety Analytics — Client Operations Guide

> **Who this guide is for**
>
> This document is written for the customer team that will own the
> system day-to-day. It assumes **no prior experience** with AWS, Python,
> or Bedrock AgentCore. Every step starts from "I do not have AWS
> installed yet." If a step references a button or a command, that
> button or command is exactly what you should click or paste.

---

## Table of Contents

1. [What this system is, in one minute](#1-what-this-system-is-in-one-minute)
2. [The big picture — how the pieces fit together](#2-the-big-picture--how-the-pieces-fit-together)
3. [Where everything lives in the code](#3-where-everything-lives-in-the-code)
4. [Step 0 — Getting onto AWS for the first time](#4-step-0--getting-onto-aws-for-the-first-time)
5. [Step 1 — Installing the tools you need locally](#5-step-1--installing-the-tools-you-need-locally)
6. [Step 2 — Cloning the code and getting it to run](#6-step-2--cloning-the-code-and-getting-it-to-run)
7. [Tuning the model — making the agent answer better](#7-tuning-the-model--making-the-agent-answer-better)
8. [Editing the playbooks — the brain of the agent](#8-editing-the-playbooks--the-brain-of-the-agent)
9. [Adding a new analysis tool](#9-adding-a-new-analysis-tool)
10. [Changing the user interface (Streamlit)](#10-changing-the-user-interface-streamlit)
11. [Adding visual graphs and charts](#11-adding-visual-graphs-and-charts)
12. [Onboarding a new client (multi-tenant expansion)](#12-onboarding-a-new-client-multi-tenant-expansion)
13. [Deployment cheat-sheet](#13-deployment-cheat-sheet)
14. [Common operations & quick links](#14-common-operations--quick-links)

---

## 1. What this system is, in one minute

VCOMM Fleet Safety Analytics is a **chatbot for fleet managers**. A user
opens a web page, types a question in English or Hebrew (for example:
"Who are my riskiest drivers this month?"), and the system answers using
real driver behavior data stored in AWS.

Behind the scenes, three things happen on every question:

1. **An AI model** (Anthropic Claude, hosted on AWS Bedrock) reads the
   question.
2. The model **decides which "tools" to use** — small Python functions
   that pull data from DynamoDB or run SQL on Athena.
3. The model **assembles the answer** in 6 sections (Answer, Insights,
   Evidence, Methodology, Recommendations, Statistics) and returns it.

You, as the customer, will mostly want to do four things:

- **Tune the model's behavior** — make answers shorter, change tone,
  add new business rules.
- **Edit the "playbook"** — the YAML files that tell the model what
  the data means, what counts as risky, and which violation has which
  severity weight.
- **Add new tools** — for example a new SQL query or a new analytic.
- **Onboard a new fleet** — bring another customer's data in and serve
  them from the same system.

All four are documented below.

---

## 2. The big picture — how the pieces fit together

```
   ┌─────────────────────┐
   │      End user       │  Browser → http://vcomm-poc-alb-...elb...
   └──────────┬──────────┘
              │ HTTP
              ▼
   ┌─────────────────────────────────────────────────────────┐
   │ Application Load Balancer (ALB)                         │
   │   /          → Streamlit frontend (ECS Fargate)         │
   │   /chat /health → FastAPI sidecar (ECS Fargate, 8080)   │
   └──────────┬──────────────────────────────────────────────┘
              │ boto3 invoke_agent_runtime
              ▼
   ┌─────────────────────────────────────────────────────────┐
   │ AWS Bedrock AgentCore Runtime                           │
   │ Container: agentcore-be (ARM64)                         │
   │ Entrypoint: agentcore_agent.py                          │
   │   1. Load config from Secrets Manager                   │
   │   2. Classify the question (in/out of scope)            │
   │   3. Hand request to a Strands Agent (Claude 4 Sonnet)  │
   │   4. Agent calls MCP tools as needed                    │
   │   5. Sanitize answer, return JSON                       │
   └──────────┬──────────────────────────────────────────────┘
              │
              ├─► AWS Secrets Manager (us-east-1)
              │     vcomm/app-config   (model, pool, pricing)
              │     vcomm/playbook     (table defs, severity, rules)
              │     vcomm/prompts      (prompt sections, refusal text)
              │
              ├─► DynamoDB (us-east-1, account 610019588209)
              │     14 FC_* tables — accessed via STS cross-account role
              │     Used for fast per-driver lookups
              │
              └─► Athena + Glue + S3 (us-east-1)
                    S3:    s3://vcomm-poc-analytics-095128162384/
                    Glue:  database "vcomm_analytics"
                    Workgroup: "vcomm-analytics"
                    Used for fleet-wide aggregations (faster than DDB scans)
```

Two AWS accounts are involved:

| Account ID      | Role                                   |
|-----------------|----------------------------------------|
| `095128162384`  | **Application account** — runs ECS, AgentCore, Athena, ECR, S3, Secrets Manager |
| `610019588209`  | **Data account** — owns the raw DynamoDB tables. Read-only role assumed by the app account |

Three AWS regions are involved:

| Region          | Why it's used |
|-----------------|---------------|
| `us-east-1`     | Application: AgentCore Runtime, ECS, ALB, Athena, S3 analytics bucket |
| `us-east-1`     | Source DynamoDB tables (FC_*) live here |
| `us-east-1`  | Default Secrets Manager region (override with `CONFIG_SECRET_REGION`) |

---

## 3. Where everything lives in the code

The repo is a single git repository. Top-level layout:

```
vcomm-ai-agentcore-poc/
├── README.md                  ← short overview
├── DEPLOYMENT.md              ← AWS deployment (CloudFormation)
├── IMPLEMENTATION_STATUS.md   ← long history of what's been built
├── QUICK_REFERENCE.md         ← URLs, ARNs, log group names
├── AWS-NAMING-CONVENTION.md   ← naming rules for AWS resources
├── CLIENT_GUIDE.md            ← THIS document
├── LOGGING_GUIDE.md           ← logs reference (sister doc)
│
├── agentcore-be/              ← BACKEND (the brain)
│   ├── Dockerfile             ← ARM64 container image
│   ├── requirements.txt       ← Python dependencies
│   ├── buildspec.yml          ← CodeBuild build script
│   ├── ecs-task-definition.json
│   ├── scripts/               ← admin scripts (run from your laptop)
│   │   ├── generate_app_config.py     ← builds the app-config secret
│   │   ├── convert_playbooks.py       ← merges playbook YAMLs → JSON
│   │   ├── generate_prompts_secret.py ← builds the prompts secret
│   │   ├── convert_driver_names.py    ← turns CSV of names → YAML
│   │   └── setup_secrets_manager.py   ← uploads all 3 secrets to AWS
│   └── src/
│       ├── agentcore_agent.py         ← entrypoint AgentCore calls
│       └── vcomm/                     ← all backend logic
│           ├── config/      ← loads secrets from Secrets Manager
│           ├── playbook/    ← 6 YAMLs — THE BRAIN. Edit these often.
│           │   ├── table_definitions.yaml
│           │   ├── driver_behavior_model.yaml
│           │   ├── correlation_rules.yaml
│           │   ├── analytics_rules.yaml
│           │   ├── limitations.yaml
│           │   └── driver_names.yaml
│           ├── prompt/      ← system prompt builder
│           │   └── system_prompt.py
│           ├── mcp_server/  ← TOOLS the model can call
│           │   └── server.py    ← 25+ Python functions, each = 1 tool
│           ├── orchestration/ ← in-scope / out-of-scope classifier
│           ├── guard/       ← post-filters on the model's output
│           ├── db/          ← data access
│           │   ├── dynamodb.py  ← per-driver queries
│           │   └── athena.py    ← fleet-wide SQL
│           ├── analytics/   ← shared math (anomaly detection, etc.)
│           ├── render/      ← formatting helpers (Hebrew/English text)
│           ├── session/     ← in-memory chat history
│           ├── cost/        ← USD cost estimation
│           ├── audit.py     ← structured JSON request logs
│           ├── mcp_pool.py  ← per-tenant worker subprocess pool
│           └── discovery/   ← one-off "scan all tables" helper
│
├── ui-frontend/               ← FRONTEND (the chat UI)
│   ├── Dockerfile
│   ├── requirements_streamlit.txt
│   └── src/
│       ├── app.py             ← Streamlit chat page
│       ├── api.py             ← FastAPI HTTP /chat endpoint
│       └── rtl_markdown.py    ← Hebrew right-to-left rendering
│
├── infrastructure/            ← CloudFormation templates (AWS resources)
│   ├── vpc-stack.yaml         ← VPC, subnets, NAT
│   ├── app-stack.yaml         ← ALB, ECS, ECR, S3, IAM
│   └── deploy.sh              ← convenience deploy script
│
├── cicd/
│   └── cicd-stack.yaml        ← CodePipeline / CodeBuild
│
├── scripts/                   ← data-engineering admin scripts
│   ├── export_to_s3.py        ← DynamoDB → S3 NDJSON exporter
│   ├── convert_to_parquet.py  ← NDJSON → Parquet conversion
│   ├── setup_athena.py        ← creates Glue DB, tables, workgroup
│   ├── incremental_export.py  ← daily/hourly delta sync
│   ├── reconcile.py           ← compares DDB vs S3 row counts
│   └── investigate_data.py    ← data-quality report
│
└── validation/                ← test harness for question quality
    ├── questions.json
    └── validation_harness.py
```

> **Mental model**: the `agentcore-be/` folder is the agent itself. The
> `ui-frontend/` folder is what the user clicks. Everything in
> `playbook/` is plain English/YAML and is meant to be edited by a
> non-developer. Everything in `mcp_server/server.py` is Python tools
> the model decides whether to call.

---

## 4. Step 0 — Getting onto AWS for the first time

You will not be able to do anything in the rest of this guide without
AWS access. Read this section even if you think you have it.

### 4.1 What you need from your AWS administrator

Ask your AWS admin (or whoever owns the AWS account `095128162384`) for
one of these two access methods. **AWS SSO is preferred**; access keys
are the fallback if your organization does not use SSO.

#### Option A — AWS SSO (preferred, no long-lived keys)

You need:

- **SSO start URL** — looks like `https://your-org.awsapps.com/start`
- **SSO region** — usually `us-east-1` or `us-east-1`
- **Account ID** — `095128162384` (the application account)
- **Permission set name** — for example `corp-ai-sandbox-devops` or
  `vcomm-developer`

#### Option B — Long-lived access keys

You need:

- **AWS Access Key ID** — looks like `AKIAIOSFODNN7EXAMPLE`
- **AWS Secret Access Key** — looks like
  `wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY`
- These should be **for an IAM user, not the root account**. The root
  account should never be used.
- The IAM user must have permissions for at least: `secretsmanager:*`,
  `bedrock-agentcore:*`, `ecs:*`, `ecr:*`, `logs:*`, `s3:*`, `athena:*`,
  `glue:*`, `cloudformation:*`. In practice the
  `vcomm-poc-developer` IAM policy already exists in the account — ask
  the admin to attach it to your user.

> **Treat these credentials like passwords.** Never commit them to git.
> Never paste them into Slack. If you think they leaked, immediately
> tell the admin to rotate them.

### 4.2 What permissions you actually need to do which task

| Task | Minimum permission |
|------|--------------------|
| Read logs | `CloudWatchLogsReadOnlyAccess` |
| Edit a playbook | `secretsmanager:PutSecretValue` on `vcomm/*` |
| Re-deploy backend | ECR push + ability to update AgentCore Runtime |
| Re-deploy frontend | ECR push + `ecs:UpdateService` on the cluster |
| Onboard new client | All of the above + new IAM role + S3 + Glue |

If you are only going to **edit playbooks** (the most common day-2
operation), permissions on `secretsmanager:GetSecretValue` and
`secretsmanager:PutSecretValue` for resources matching `vcomm/*` are
enough.

---

## 5. Step 1 — Installing the tools you need locally

You only have to do this once, on the laptop you will use to manage
the system.

### 5.1 Install the AWS CLI v2

The AWS CLI is the command-line tool that talks to AWS. Without it you
cannot deploy or even read secrets.

**Windows**

1. Open this link in a browser:
   `https://awscli.amazonaws.com/AWSCLIV2.msi`
2. Run the downloaded `.msi` and click through the installer.
3. Open a fresh **PowerShell** or **Command Prompt** window and run:
   ```powershell
   aws --version
   ```
   You should see `aws-cli/2.x.x ...`. If not, restart the terminal.

**macOS**

```bash
curl "https://awscli.amazonaws.com/AWSCLIV2.pkg" -o "AWSCLIV2.pkg"
sudo installer -pkg AWSCLIV2.pkg -target /
aws --version
```

**Linux**

```bash
curl "https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip" -o "awscliv2.zip"
unzip awscliv2.zip
sudo ./aws/install
aws --version
```

### 5.2 Configure the AWS CLI

#### If you got SSO credentials (Option A)

Run **once**:

```bash
aws configure sso
```

The wizard will ask for:

- SSO start URL → paste what your admin gave you
- SSO region → e.g. `us-east-1`
- Account ID → `095128162384`
- Role name → e.g. `corp-ai-sandbox-devops`
- Default region → `us-east-1`
- Default output format → `json`
- **Profile name** → call it `vcomm` (or anything you like)

From now on, every time you start a new terminal, log in with:

```bash
aws sso login --profile vcomm
```

This opens a browser and asks you to confirm. After you click "Allow",
you have AWS access for ~8 hours.

To use this profile by default in your terminal:

```bash
# Mac/Linux
export AWS_PROFILE=vcomm

# Windows PowerShell
$env:AWS_PROFILE = "vcomm"
```

#### If you got access keys (Option B)

Run **once**:

```bash
aws configure --profile vcomm
```

Paste the Access Key ID, Secret Access Key, region (`us-east-1`), and
output format (`json`). Done.

### 5.3 Verify it works

```bash
aws sts get-caller-identity --profile vcomm
```

You should see your account ID and the role/user name. If you see an
error like "Unable to locate credentials" or "ExpiredToken", redo the
login step.

### 5.4 Other tools you'll want

| Tool | Why | Install |
|------|-----|---------|
| **Python 3.10+** | To run the playbook upload scripts on your laptop | https://www.python.org/downloads/ |
| **Docker Desktop** | To rebuild the backend or frontend containers | https://www.docker.com/products/docker-desktop/ |
| **Git** | To pull the code | https://git-scm.com/downloads |
| **VS Code** | To edit the YAML files comfortably | https://code.visualstudio.com/ |

You only need Docker if you will rebuild and re-deploy the application.
For day-to-day playbook editing, **Python + AWS CLI is enough**.

---

## 6. Step 2 — Cloning the code and getting it to run

```bash
# Get the code
git clone <repository-url> vcomm-ai-agentcore-poc
cd vcomm-ai-agentcore-poc

# Set up a Python virtual environment (so you don't mess with system Python)
python -m venv .venv

# Activate it
# Mac/Linux:
source .venv/bin/activate
# Windows PowerShell:
.venv\Scripts\Activate.ps1

# Install dependencies
pip install -r agentcore-be/requirements.txt
pip install -r ui-frontend/requirements_streamlit.txt
```

To make the code runnable as scripts on your laptop:

```bash
# Mac/Linux:
export PYTHONPATH="$PWD/agentcore-be/src"

# Windows PowerShell:
$env:PYTHONPATH = "$PWD\agentcore-be\src"
```

You don't need to run the agent locally to do most operations — the
agent runs in AWS. You will mainly run the **scripts** in
`agentcore-be/scripts/` from your laptop to update what the deployed
agent reads from Secrets Manager.

---

## 7. Tuning the model — making the agent answer better

There are **three places** to change how the agent answers. They go
from "edit a YAML, takes 30 seconds" to "rebuild the container".

### 7.1 Quickest tuning: edit `vcomm/prompts` (no code change)

The `vcomm/prompts` Secrets Manager secret holds **all the natural-language
guidance** the model reads on every request. Things like:

- The 6-section response format
- Hebrew/English language handling
- Severity-rendering rules ("always cite the weight points verbatim")
- The recommendations scope guardrail
- The refusal template (what to say when a question is out of scope)

**To edit it**, the easiest path is the AWS Console:

1. Open the AWS Console → search for **Secrets Manager** → switch to
   region **us-east-1**
2. Click on the secret named **`vcomm/prompts`**
3. Click **Retrieve secret value** → **Edit**
4. Change the text inside the JSON. **Do not break the JSON** — keep
   all quotes and commas in place.
5. Click **Save**.

Changes are picked up by the agent **within 5 minutes** (the config
loader caches secrets for 5 minutes — see
[config_loader.py](agentcore-be/src/vcomm/config/config_loader.py:71)).
You can wait, or you can force a faster refresh by re-deploying the
backend (see §13).

> **Tip**: if you want to author the prompts in your editor first
> (recommended), edit
> [agentcore-be/scripts/generate_prompts_secret.py](agentcore-be/scripts/generate_prompts_secret.py)
> in your repo, then run:
> ```bash
> cd agentcore-be
> python scripts/generate_prompts_secret.py -o scripts/output/prompts.json
> python scripts/setup_secrets_manager.py --input-dir scripts/output \
>     --profile vcomm --region us-east-1
> ```
> This regenerates and uploads the secret in one shot.

### 7.2 Tune the model itself: edit `vcomm/app-config`

The `vcomm/app-config` secret controls **runtime behavior**:

- `model.model_id` → which Claude model to use
  (default `us.anthropic.claude-sonnet-4-20250514-v1:0`).
  Change to a different model ID to swap models.
- `mcp_pool.max_workers_per_tenant` → concurrency per tenant
- `session.ttl_seconds` → how long a chat history is remembered
- `cost_limits.max_cost_per_request_usd` → request cost ceiling
- `pricing.input_per_1k`, `output_per_1k`, `thinking_per_1k` → token prices
  used by the cost tracker
- `out_of_scope_patterns` → list of regex patterns that get rejected
  with the refusal template

Edit it the same way as `vcomm/prompts` (Console → Secrets Manager →
edit JSON), or regenerate from
[generate_app_config.py](agentcore-be/scripts/generate_app_config.py:20).

### 7.3 Switching to a different Claude version

1. Open `vcomm/app-config` in Secrets Manager.
2. Replace `model.model_id` with the new ID. Examples:
   - `us.anthropic.claude-sonnet-4-20250514-v1:0` (current)
   - `us.anthropic.claude-3-5-sonnet-20241022-v2:0`
3. Save. The change takes effect on the next request after the 5-minute
   cache expires.

> **Important**: the model must be enabled in your AWS Bedrock console.
> Go to Bedrock → **Model access** in `us-east-1` and request access if
> you see "Access denied" errors after switching.

---

## 8. Editing the playbooks — the brain of the agent

The "playbook" is **6 YAML files** in
[agentcore-be/src/vcomm/playbook/](agentcore-be/src/vcomm/playbook/).
These files describe to the model:

1. **What tables exist** and what each column means
2. **Driver behavior model** — risk classes, severity weights, fleet score
3. **Correlation rules** — how violations relate to each other
4. **Analytics rules** — anomaly z-scores, location rendering, weekly windows
5. **Limitations** — known gaps, things the agent must NOT claim
6. **Driver names** — code → human-readable Hebrew name mapping

The 6 YAMLs are merged into a single JSON and uploaded as the
`vcomm/playbook` secret.

### 8.1 The 6 playbook files

| File | What you change here |
|------|----------------------|
| `table_definitions.yaml` | Column meaning, partition keys, sort keys, fleet metadata, geographic region |
| `driver_behavior_model.yaml` | **Most edited file.** Risk classification thresholds, **severity weight points** per violation type, fleet safety score formula, baselines |
| `correlation_rules.yaml` | "If X happens, what often happens too" — used by the model to suggest causes |
| `analytics_rules.yaml` | Anomaly thresholds (z-score), trailing windows, location boundaries (city polygons) |
| `limitations.yaml` | What the agent must say "I cannot answer" to. Use this to disable specific question types |
| `driver_names.yaml` | Driver code → Hebrew name mapping. Generated from the customer CSV by `convert_driver_names.py` |

### 8.2 Editing a playbook step-by-step

Example: you want to **change the threshold for "high risk" drivers**
from a score of 49 to 55.

1. Open
   [agentcore-be/src/vcomm/playbook/driver_behavior_model.yaml](agentcore-be/src/vcomm/playbook/driver_behavior_model.yaml).
2. Find the `risk_classification:` block.
3. Change `high_risk.max_score` from `49` to `55` and
   `risky.min_score` from `50` to `56`.
4. Save the file.
5. Bump the `version:` field at the top of the file (helpful for audit
   logs — the new version shows up in CloudWatch as `playbook=<version>`).
6. Re-merge and re-upload:
   ```bash
   cd agentcore-be
   python scripts/convert_playbooks.py -o scripts/output/playbook.json
   python scripts/setup_secrets_manager.py \
       --input-dir scripts/output \
       --profile vcomm --region us-east-1
   ```
7. Wait up to 5 minutes for the cache to refresh, or redeploy.

### 8.3 Adding a new severity weight

Open `driver_behavior_model.yaml`, find `severity_weights:`, and add an
entry:

```yaml
- violation_type: my_new_violation
  weight_points: 4
  description_en: A short English description
  description_he: תיאור קצר בעברית
  data_available: true
```

Re-run `convert_playbooks.py` and `setup_secrets_manager.py` as above.

### 8.4 Updating driver names

The customer ships a CSV with columns `code, name_he, region`. Convert
it once:

```bash
cd agentcore-be
python scripts/convert_driver_names.py \
    --input /path/to/drivers.csv \
    --output src/vcomm/playbook/driver_names.yaml

# Then re-merge and re-upload
python scripts/convert_playbooks.py -o scripts/output/playbook.json
python scripts/setup_secrets_manager.py --input-dir scripts/output \
    --profile vcomm --region us-east-1
```

### 8.5 What happens if a YAML is broken

The agent will **refuse to start** and log a `ConfigurationError` to
CloudWatch. You'll see this in the runtime log group with the message
`System configuration error. Please contact support.` for every request.
Roll back by re-uploading the previous JSON.

> **Always keep a backup**. Before uploading, copy the existing secret
> value to a local file:
> ```bash
> aws secretsmanager get-secret-value \
>     --secret-id vcomm/playbook \
>     --region us-east-1 \
>     --profile vcomm \
>     --query SecretString --output text > playbook-backup-$(date +%F).json
> ```

---

## 9. Adding a new analysis tool

A "tool" is a Python function that the LLM can choose to call. There
are 25+ tools today, all defined in
[agentcore-be/src/vcomm/mcp_server/server.py](agentcore-be/src/vcomm/mcp_server/server.py).
Each tool is one Python function preceded by `@mcp.tool()`.

### 9.1 The shape of a tool

```python
@mcp.tool()
def my_new_tool(driver_id: str, weeks: int = 4) -> str:
    """Short description the LLM reads to decide when to call this.

    Args:
        driver_id: Numeric driver code (string).
        weeks:     How many weeks back to look. Defaults to 4.

    Returns: JSON string with keys ``...``.
    """
    logger.info("my_new_tool(driver_id=%s, weeks=%d)", driver_id, weeks)

    # 1. Validate input
    # 2. Hit DynamoDB or Athena
    # 3. Compute the answer
    # 4. Return as JSON

    result = {"driver_id": driver_id, "answer": 42}
    _log_tool_trace("my_new_tool",
                    params={"driver_id": driver_id, "weeks": weeks},
                    result_summary={"total": 1})
    return _json(result)
```

Three things make this work:

- **`@mcp.tool()`** — registers the function with the MCP server so the
  LLM can see it.
- **Docstring** — the LLM literally reads this to decide whether to use
  the tool. Make it action-oriented and specific.
- **Type hints + JSON return** — keep parameters simple
  (`str`, `int`, `float`) and return `_json(...)` so the model can
  parse it.

### 9.2 Where to put the data access

- **Per-driver lookups (fast, <1s)** → use the helpers in
  [agentcore-be/src/vcomm/db/dynamodb.py](agentcore-be/src/vcomm/db/dynamodb.py):
  `query_table()`, `scan_table()`, `describe_table()`. They handle
  cross-account STS role assumption and pagination.
- **Fleet-wide aggregations (across all drivers)** → use the Athena
  helper in [agentcore-be/src/vcomm/db/athena.py](agentcore-be/src/vcomm/db/athena.py):
  `run_query(sql)` or `run_query_with_meta(sql)`. Athena queries the
  Parquet/NDJSON exports in S3 and is much faster than scanning
  DynamoDB.

### 9.3 Adding a tool, end to end

1. Open `agentcore-be/src/vcomm/mcp_server/server.py`.
2. Scroll to the bottom and add a new function with `@mcp.tool()`.
3. Write the docstring carefully — it is the LLM's only documentation.
4. Implement the body using `vcomm.db.dynamodb` or `vcomm.db.athena`.
5. Add a `_log_tool_trace(...)` call at the end so it shows up in
   CloudWatch (see [LOGGING_GUIDE.md](LOGGING_GUIDE.md)).
6. Rebuild the backend container and update AgentCore Runtime
   (see §13).

### 9.4 Telling the model your new tool exists

The model discovers tools automatically when the MCP subprocess starts
up — there is no separate registry. **But** — if you want the LLM to
prefer your tool in certain situations, mention the tool by name in
the playbook (`analytics_rules.yaml` is a good spot) or in the
`vcomm/prompts` secret.

### 9.5 Helpful patterns already in the code

- **Driver-name enrichment** — call `_enrich_drivers_inplace(result)`
  before returning. Adds `driver_display` so the LLM can use
  human-readable names.
- **Severity weights** — call `_weight_points(violation_type)` to
  attach the customer's weight table to your output.
- **Fleet scope guard** — call `_fleet_scope_guard(...)` to refuse
  fleet queries with too few drivers.
- **Date conversion** — never compute Unix timestamps in your tool
  body. Tell the LLM (in the docstring) to call
  `convert_date_to_timestamps` first and pass the integer ts to your
  tool.

---

## 10. Changing the user interface (Streamlit)

The chat UI is one Python file:
[ui-frontend/src/app.py](ui-frontend/src/app.py). It uses
[Streamlit](https://streamlit.io/) — a framework where you write Python
and Streamlit renders the page.

### 10.1 Common UI changes

| What you want | Where to edit |
|---------------|---------------|
| Change the page title or icon | `configure_page()` in app.py |
| Add or remove the example question buttons | `QUICK_START_QUESTIONS` and `QUICK_START_QUESTIONS_HE` lists |
| Tweak colors / CSS | the `<style>` block inside `configure_page()` |
| Add a new sidebar control | `render_sidebar()` |
| Show the cost / token usage differently | `render_cost()` and `render_tool_trace()` |
| Add a button that runs a specific question | follow the pattern of `render_quick_start()` |

### 10.2 Running the UI locally

```bash
cd ui-frontend/src
streamlit run app.py
```

This opens `http://localhost:8501`. The local UI **still talks to the
deployed AgentCore Runtime in AWS** — make sure you have AWS
credentials in your terminal (`aws sso login --profile vcomm`).

You can override which runtime it talks to:

```bash
# Mac/Linux
export AGENTCORE_RUNTIME_ARN="arn:aws:bedrock-agentcore:us-east-1:095128162384:runtime/..."
export AWS_DEFAULT_REGION="us-east-1"

# Windows PowerShell
$env:AGENTCORE_RUNTIME_ARN = "..."
$env:AWS_DEFAULT_REGION = "us-east-1"
```

---

## 11. Adding visual graphs and charts

Streamlit has built-in chart support that takes ~5 lines of code.

### 11.1 The simplest case — a Plotly chart from a DataFrame

Suppose you want to add a "Top 5 risky drivers" bar chart. The data
already comes back from the agent as JSON in `response["tool_trace"]`.

In `ui-frontend/src/app.py`, add after `render_assistant_response`:

```python
import pandas as pd
import plotly.express as px

def render_chart(tool_trace):
    """If the agent called rank_drivers, show a bar chart of the result."""
    for step in tool_trace:
        if step.get("tool") == "rank_drivers":
            # tool returns a JSON string in step["output"]; parse it
            data = json.loads(step.get("output", "{}"))
            rows = data.get("rankings", [])[:5]
            if not rows:
                return
            df = pd.DataFrame(rows)
            fig = px.bar(df, x="driver_display", y="violation_count",
                         title="Top 5 Risky Drivers")
            st.plotly_chart(fig, use_container_width=True)
```

Call it from `render_assistant_response()`:

```python
render_chart(response.get("tool_trace", []))
```

Add `plotly` to `ui-frontend/requirements_streamlit.txt`, rebuild the
frontend container, and redeploy ECS.

### 11.2 Map of violations

```python
import pydeck as pdk

def render_hotspot_map(tool_trace):
    for step in tool_trace:
        if step.get("tool") == "find_violation_hotspots":
            data = json.loads(step.get("output", "{}"))
            hotspots = data.get("hotspots", [])
            if not hotspots:
                return
            df = pd.DataFrame(hotspots)
            st.map(df.rename(columns={"lat": "latitude", "long": "longitude"}))
```

`st.map` uses OpenStreetMap and needs no API key. For nicer styling,
use `pydeck` or `folium`.

### 11.3 The bigger picture — what to chart

The richest source of structured data is the `tool_trace` array in the
agent response. Every tool invocation is logged with its input and its
JSON result. To visualise something new:

1. Pick a tool whose output you want to chart.
2. Find its return schema in `mcp_server/server.py` (read the function
   body — the keys it puts in the result dict).
3. Build a `render_*` function in `app.py` that reads that schema and
   draws a Streamlit/Plotly chart.

> **Tip**: if a tool's output is hard to chart, write a thin **wrapper
> tool** whose only job is to reshape the data into a chart-friendly
> format. Keep the original tool intact.

---

## 12. Onboarding a new client (multi-tenant expansion)

This is the big one. The system is already **multi-tenant aware** —
every request carries a `tenant_id`, and there is a per-tenant MCP
worker pool, per-tenant session store, and per-tenant prompt cache.
What you have to add for a new client is:

1. Their **DynamoDB tables** (or a copy of the schema, populated with
   their data) in some AWS account.
2. A **cross-account read role** the application account can assume.
3. An **S3 export** of those tables (with Parquet partitions) so
   Athena can query them.
4. A **Glue catalog entry** pointing Athena at the Parquet.
5. A **per-tenant playbook** — a YAML that overrides
   `driver_names`, `table_definitions.fleet_metadata`, and any
   weight differences.
6. Tenant-aware secret naming (e.g. `vcomm/tenant-acme/playbook`).

The existing single-tenant code uses **one shared secret** for all
tenants. To go true multi-tenant you have two approaches.

### 12.1 Approach A — One shared secret, tenant-aware playbook (simplest)

Add a top-level `tenants:` block to the playbook with per-tenant
overrides:

```yaml
tenants:
  default:
    driver_names: { ... }
    fleet_metadata: { driver_count: 88, ... }
  acme:
    driver_names: { ... acme drivers ... }
    fleet_metadata: { driver_count: 250, ... }
    severity_weights: [ ... per-customer overrides ... ]
```

In `system_prompt.py`, look up the right block by `tenant_id` before
composing the prompt. This keeps **one secret** and **one runtime**
but lets the agent answer differently per customer.

### 12.2 Approach B — One secret per tenant (cleaner separation)

Use the existing env vars in
[config_loader.py](agentcore-be/src/vcomm/config/config_loader.py:36):

```bash
SECRET_APP_CONFIG=vcomm/tenant-acme/app-config
SECRET_PLAYBOOK=vcomm/tenant-acme/playbook
SECRET_PROMPTS=vcomm/tenant-acme/prompts
```

Each tenant gets their own AgentCore Runtime, deployed from the same
container image with different env vars. The frontend or API picks the
right runtime ARN from a tenant directory at request time.

### 12.3 Connecting the data

This is the heart of "single source of truth in DynamoDB + S3
copy with Parquet". For each new client:

#### Step 1 — Land their data in DynamoDB

The cleanest pattern is one DynamoDB table per signal type, in one
client-specific account, named like the existing `FC_*` schema:
`FC_<Client>_<Signal>_agg`. All tables share:

- **Partition key** `driver` (string)
- **Sort key** `ts` (number, Unix epoch seconds)
- **GSI** `Vehicle_ID-ts-index`

If the client cannot give you DynamoDB, land the data in S3 first
(NDJSON or CSV), then use AWS Glue or a Lambda to push it into
DynamoDB. Or skip DynamoDB entirely (Approach C below).

#### Step 2 — Create a cross-account read role

In the **client's account**, create an IAM role:

- Name: `role-<client>-dynamodb-cross-account-read`
- Trust policy: principal is `arn:aws:iam::095128162384:root` (your app
  account)
- Permissions: `dynamodb:Query`, `dynamodb:Scan`,
  `dynamodb:DescribeTable`, `dynamodb:BatchGetItem` on the client's
  `FC_*` tables.

Update the `dynamodb.cross_account_role_arn` in `vcomm/app-config` (or
the per-tenant secret) to point at the new role.

#### Step 3 — Export to S3 as Parquet (the analytics copy)

This is the script that already exists for the current customer:
[scripts/export_to_s3.py](scripts/export_to_s3.py).

```bash
# 1. One-time full export (NDJSON)
python scripts/export_to_s3.py \
    --tables violation \
    --bucket vcomm-poc-analytics-095128162384 \
    --prefix tenant-acme/

# Use --parallel for the big drive_agg table:
python scripts/export_to_s3.py \
    --tables drive_agg \
    --parallel \
    --bucket vcomm-poc-analytics-095128162384 \
    --prefix tenant-acme/

# 2. Convert to partitioned Parquet (much smaller, much faster to query)
python scripts/convert_to_parquet.py \
    --bucket vcomm-poc-analytics-095128162384 \
    --prefix tenant-acme/ \
    --partition-by year_month
```

#### Step 4 — Register Parquet in Glue / Athena

```bash
python scripts/setup_athena.py --tenant acme --parquet
```

This creates Glue tables under the database `vcomm_analytics` (or
`vcomm_analytics_acme` if you want hard separation).

#### Step 5 — Keep S3 in sync

The first export is a snapshot. To keep it fresh, run
[scripts/incremental_export.py](scripts/incremental_export.py) on a
schedule (every hour, for example, via EventBridge → Lambda → ECS
task). It uses a high-water-mark stored in an S3 manifest and only
exports new rows.

#### Step 6 — Update the playbook

Add the new client's `driver_names`, `fleet_metadata`, and any
client-specific severity weights to the playbook (Approach A) or to
their own playbook secret (Approach B). Re-upload as in §8.

#### Step 7 — Smoke test

Send a test question through `/chat` with the new tenant_id:

```bash
curl -X POST https://<your-alb>/chat \
  -H "Content-Type: application/json" \
  -d '{"message":"Top 3 riskiest drivers", "tenant_id":"acme"}'
```

### 12.4 Data architecture summary (DynamoDB ↔ S3/Parquet)

| Workload | Storage | Why |
|----------|---------|-----|
| Per-driver lookups (profile, events, trend, anomaly) | **DynamoDB** in client account | Sub-second latency on partition key |
| Fleet-wide rankings, distributions, anomaly sweeps | **Parquet on S3 + Athena** in app account | Single SQL query in 2-30s vs scanning 20M+ DDB rows for minutes |
| Pre-aggregated monthly views (e.g. `driver_monthly_summary`) | **Athena CTAS** to a separate Parquet table | ~750 rows instead of 20M — instant queries |

Everything is reproducible: the source of truth lives in DynamoDB; S3
is a queryable mirror; Glue is the schema layer; Athena is the engine.
You can drop and re-build the S3/Glue layer any time without losing
data.

### 12.5 Multi-tenant checklist

When you onboard a new customer, tick all of these off:

- [ ] Cross-account IAM role created in their account
- [ ] DynamoDB tables exist with `driver` (S) PK, `ts` (N) SK
- [ ] Initial S3 export run, S3 manifest written
- [ ] NDJSON converted to partitioned Parquet
- [ ] Glue tables registered, queryable from Athena
- [ ] Driver-names CSV converted to YAML
- [ ] Playbook section added (Approach A) or new secret created (Approach B)
- [ ] `vcomm/app-config` updated with the new cross-account role ARN
  (or new tenant block)
- [ ] Incremental export schedule set up (EventBridge cron)
- [ ] Smoke test passes with `tenant_id=<new-client>`

---

## 13. Deployment cheat-sheet

These are the commands you'll run after making any code change. For a
playbook-only change (§8), you don't need any of this — the secret
update is enough.

### 13.1 Backend (AgentCore Runtime, ARM64)

```bash
# 1. Log Docker into the application account ECR
aws ecr get-login-password --region us-east-1 --profile vcomm | \
  docker login --username AWS --password-stdin \
  095128162384.dkr.ecr.us-east-1.amazonaws.com

# 2. Build ARM64 image (REQUIRED — AgentCore is ARM-only)
cd agentcore-be
docker build --platform linux/arm64 \
  -t 095128162384.dkr.ecr.us-east-1.amazonaws.com/vcomm-backend:latest .

# 3. Push
docker push 095128162384.dkr.ecr.us-east-1.amazonaws.com/vcomm-backend:latest

# 4. Update the runtime in AWS Console:
#    Bedrock → AgentCore → Runtimes → VcommPocBackendRuntime-MT7IeO8GKG
#    → Update runtime → Save. The new image is pulled on the next call.
```

### 13.2 Frontend (Streamlit + FastAPI on ECS Fargate)

```bash
cd ui-frontend

docker build -t 095128162384.dkr.ecr.us-east-1.amazonaws.com/vcomm-frontend:latest .
docker push 095128162384.dkr.ecr.us-east-1.amazonaws.com/vcomm-frontend:latest

# Force ECS to pull the new image:
aws ecs update-service \
    --cluster vcomm-poc-cluster \
    --service vcomm-poc-frontend-service \
    --force-new-deployment \
    --region us-east-1 \
    --profile vcomm
```

### 13.3 Secrets only (most common)

```bash
cd agentcore-be
python scripts/convert_playbooks.py -o scripts/output/playbook.json
python scripts/generate_app_config.py -o scripts/output/app-config.json
python scripts/generate_prompts_secret.py -o scripts/output/prompts.json
python scripts/setup_secrets_manager.py \
    --input-dir scripts/output \
    --profile vcomm --region us-east-1

# Optional: dry-run to preview the diff
python scripts/setup_secrets_manager.py \
    --input-dir scripts/output --dry-run \
    --profile vcomm --region us-east-1
```

---

## 14. Common operations & quick links

### 14.1 Key URLs and ARNs

| Thing | Value |
|-------|-------|
| Frontend URL | `http://vcomm-poc-alb-14166368.us-east-1.elb.amazonaws.com` |
| Application account | `095128162384` |
| Data account (DynamoDB) | `610019588209` |
| Application region | `us-east-1` |
| Data region | `us-east-1` |
| Secrets region | `us-east-1` |
| Backend runtime | `arn:aws:bedrock-agentcore:us-east-1:095128162384:runtime/VcommPocBackendRuntime-MT7IeO8GKG` |
| ECS cluster | `vcomm-poc-cluster` |
| ECS service | `vcomm-poc-frontend-service` |
| Backend ECR | `095128162384.dkr.ecr.us-east-1.amazonaws.com/vcomm-backend` |
| Frontend ECR | `095128162384.dkr.ecr.us-east-1.amazonaws.com/vcomm-frontend` |
| Analytics S3 bucket | `vcomm-poc-analytics-095128162384` |
| Glue database | `vcomm_analytics` |
| Athena workgroup | `vcomm-analytics` |
| Cross-account role | `arn:aws:iam::610019588209:role/role-vcomm-dynamodb-cross-account-read` |

### 14.2 Where to look for what

| Question | File / Resource |
|----------|-----------------|
| "Why did the model give that answer?" | CloudWatch logs (see [LOGGING_GUIDE.md](LOGGING_GUIDE.md)) |
| "How is severity calculated?" | [driver_behavior_model.yaml](agentcore-be/src/vcomm/playbook/driver_behavior_model.yaml) `severity_weights` |
| "What does this column mean?" | [table_definitions.yaml](agentcore-be/src/vcomm/playbook/table_definitions.yaml) |
| "How do I disable a question type?" | Add a regex to `out_of_scope_patterns` in `vcomm/app-config` |
| "Where do prompts come from?" | `vcomm/prompts` Secrets Manager + [system_prompt.py](agentcore-be/src/vcomm/prompt/system_prompt.py) |
| "How does the agent know about driver names?" | [driver_names.yaml](agentcore-be/src/vcomm/playbook/driver_names.yaml) (regenerated from CSV) |
| "Why is X slow?" | Check Athena query history in console; check [LOGGING_GUIDE.md](LOGGING_GUIDE.md) for `latency_ms` lines |
| "How much did today's traffic cost?" | CloudWatch Logs Insights on the cost log lines (see logging guide) |

### 14.3 Help, things broke

1. **All requests fail with "System configuration error"** → a Secrets
   Manager secret is missing or has invalid JSON. Check the
   `vcomm/*` secrets in `us-east-1` and re-upload from your local
   working copy.
2. **All requests fail with "tenant configuration may be incorrect"**
   → not actually a tenant problem; the request payload is missing
   `tenant_id`. The frontend always sends `default`.
3. **Runtime is "Failed" in the AgentCore console** → check the
   runtime logs (`/aws/vendedlogs/bedrock-agentcore/runtime/...`).
   Most common cause: the container is x86, not ARM64. Rebuild with
   `--platform linux/arm64`.
4. **Frontend shows "AgentCore invocation failed"** → check
   `/ecs/vcomm-poc-frontend` logs. Most common cause: the ECS task
   role lost permission to invoke the runtime, or the runtime ARN
   changed and was not updated in the task definition.
5. **A specific question always times out** → ALB has a 60s timeout.
   Long Athena queries should be cached or pre-aggregated; see
   `driver_monthly_summary` in
   [scripts/setup_athena.py](scripts/setup_athena.py) for the
   pre-aggregation pattern.

---

## Where to go next

- For everything related to logs and observability, read the sister
  document **[LOGGING_GUIDE.md](LOGGING_GUIDE.md)**.
- For the historical context of what was built and why, read
  [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md).
- For the original deployment runbook (CloudFormation stack creation),
  read [DEPLOYMENT.md](DEPLOYMENT.md).

If something in this guide is unclear, treat it as a documentation bug
and ask for it to be improved — this guide is meant to be the single
operational reference for the team owning the system.
