def lambda_handler(event, context):
# Copilot guidance — Vcomm AI (concise)

Below are the minimal, high-value rules and examples an AI coding assistant must follow to be productive in this repo.

- Big picture: frontend (Streamlit in `s3-ui-fe/`) and backend AgentCore container (`agentcore-be/`) both served by ALB. ALB routes `/` to frontend (ECS), and `/chat`, `/health`, `/sessions/*` to backend AgentCore Runtime (FastAPI + multi-agent RAG pipeline). Vector/indices live in `s3-lancebedrock/` (LanceDB on S3). See `README.md` for architecture diagram.

- Core patterns to follow (code examples):
  - Orchestrator pattern: `agentcore-be/src/orchestrator.py` — 5-stage pipeline (clarifier, query_generator, RAG search, interpreter, repairer). Agents live under `agentcore-be/src/agents/` and follow an async `process`/`clarify` style, returning JSON-parsable output.
  - Config: `agentcore-be/src/config.py` exposes a singleton `settings` read from env vars (use it instead of hardcoding values like model IDs, k, buckets).
  - AgentCore handler: `agentcore-be/agentcore_agent.py` uses Strands Agents SDK and calls `initialize_orchestrator()` at cold-start; preserve global init behavior when editing.
  - Prompts: `agentcore-be/prompts/*.txt` are the canonical prompt templates — prefer editing prompts there rather than inline strings.

- Important workflows (preserve exact files/commands):
  - Infra is multi-stack CloudFormation: `infrastructure/vpc-stack.yaml` then `infrastructure/app-stack.yaml` (see `infrastructure/deploy.sh`). Follow the phased deployment (stop for approval between phases).
  - Typical deploy steps: deploy VPC stack, deploy app stack, build & push frontend/backend images to ECR, update ECS/AgentCore Runtime. See `README.md` and `infrastructure/deploy.sh` for exact commands.

- Project conventions you must respect:
  - Naming: follow `AWS-NAMING-CONVENTION.md` (lowercase, hyphens, `<object>-<env>-<name>`). Do not invent names.
  - Async-first backend: use async/await in agents and I/O paths. Blocking calls must be avoided unless wrapped appropriately.
  - JSON-first agent responses: agents return structured JSON and callers use parsing with fallbacks (`_parse_json_response()` pattern). Keep output deterministic.
  - Logging style: use structured logging and emoji prefixes (e.g., `logger.info("🚀 ...")`) — preserve existing logging tone.
  - No new top-level files without explicit instruction (especially CloudFormation). Prefer modifying existing templates.

- Key file pointers (quick):
  - orchestrator: `agentcore-be/src/orchestrator.py` (pipeline flow)
  - config/settings: `agentcore-be/src/config.py` (env-driven)
  - agentcore entry: `agentcore-be/agentcore_agent.py` (Strands Agents SDK adapter)
  - prompts: `agentcore-be/prompts/*.txt`
  - infra: `infrastructure/vpc-stack.yaml`, `infrastructure/app-stack.yaml`, `infrastructure/deploy.sh`

- When editing: always
  1. Check `settings` in `config.py` for env var names and defaults.
  2. Search for similar implementations under `src/agents/` before adding patterns.
  3. Keep CloudFormation parameter-driven (`ProjectName`, `Environment`). Use `Fn::ImportValue`/`!Sub` for cross-stack refs.

If anything is unclear or you'd like a slightly longer developer-facing version (examples of agent JSON payloads, recommended unit tests, or a short lint/test command), tell me which section to expand and I will iterate.
