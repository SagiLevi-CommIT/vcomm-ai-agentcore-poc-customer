# vcomm AI POC — Deployment Workplan

**Customer:** vcomm  
**Account:** 095128162384 (POC) | DynamoDB source: 610019588209  
**Region:** us-east-1  
**Repo:** codecommit::us-east-1://vcomm-ai-agentcore-poc  
**Model:** `anthropic.claude-sonnet-4-20250514-v1:0`  

---

> ⛔ **STOP before each phase for approval**  
> ⚠️ AgentCore Runtime AZ support: **use1-az1, use1-az2, use1-az4 ONLY**  
> ⚠️ Backend image must be **ARM64**  
> ⚠️ Image tags must use **build_id** — no `latest`  

---

## Phase 1 — VPC Stack

**CF Stack:** `vcomm-poc-vpc` → `infrastructure/vpc-stack.yaml`

### Pre-checks
- [ ] Verify no existing `vcomm-poc-vpc` stack in us-east-1
- [ ] Confirm account credentials: `aws sts get-caller-identity` → expect `095128162384`

### Deploy
```bash
aws cloudformation create-stack \
  --stack-name vcomm-poc-vpc \
  --template-body file://infrastructure/vpc-stack.yaml \
  --parameters \
    ParameterKey=ProjectName,ParameterValue=vcomm \
    ParameterKey=Environment,ParameterValue=poc \
    ParameterKey=VpcCidr,ParameterValue=10.145.16.0/20 \
    ParameterKey=AvailabilityZone1,ParameterValue=us-east-1a \
    ParameterKey=AvailabilityZone2,ParameterValue=us-east-1b \
  --region us-east-1

aws cloudformation wait stack-create-complete --stack-name vcomm-poc-vpc --region us-east-1
```

### Verify
- [ ] Stack status = `CREATE_COMPLETE`
- [ ] VPC CIDR = `10.145.16.0/20`
- [ ] 6 subnets created:
  - `net-dev-private-az1` 10.145.16.0/24
  - `net-dev-private-az2` 10.145.17.0/24
  - `net-dev-public-az1`  10.145.18.0/24
  - `net-dev-public-az2`  10.145.19.0/24
  - `net-dev-data-az1`    10.145.20.0/24
  - `net-dev-data-az2`    10.145.21.0/24
- [ ] 1 NAT Gateway only (public subnet)
- [ ] 1 private RTB shared by all 4 private subnets
- [ ] Internet Gateway attached
- [ ] CloudFormation exports available (subnets, VPC ID, SGs)

---

## Phase 2 — App Stack

**CF Stack:** `vcomm-poc-app` → `infrastructure/app-stack.yaml`

### What it creates
- IAM roles: ECS task role, AgentCore execution role
- ECR repos: `vcomm-frontend`, `vcomm-backend`
- ECS Cluster: `vcomm-poc-cluster`
- ALB (internet-facing): public subnets, SG open to 0.0.0.0/0 on 80
- ALB listener rules:
  - `/` → ECS frontend target group
  - `/chat`, `/health`, `/sessions/*` → AgentCore target group
- CloudWatch log groups: `/ecs/vcomm-poc-frontend`, `/aws/agentcore/vcomm-poc-backend`

### Deploy
```bash
aws cloudformation create-stack \
  --stack-name vcomm-poc-app \
  --template-body file://infrastructure/app-stack.yaml \
  --parameters \
    ParameterKey=ProjectName,ParameterValue=vcomm \
    ParameterKey=Environment,ParameterValue=poc \
    ParameterKey=VPCStackName,ParameterValue=vcomm-poc-vpc \
  --capabilities CAPABILITY_NAMED_IAM \
  --region us-east-1

aws cloudformation wait stack-create-complete --stack-name vcomm-poc-app --region us-east-1
```

### Verify
- [ ] Stack status = `CREATE_COMPLETE`
- [ ] ECR repos exist: `vcomm-frontend`, `vcomm-backend`
- [ ] ECS cluster `vcomm-poc-cluster` active
- [ ] ALB DNS resolvable (note DNS name for testing)
- [ ] ALB SG: inbound 80 from `0.0.0.0/0`
- [ ] ECS SG: inbound from ALB SG only
- [ ] AgentCore execution role ARN exported
- [ ] CloudWatch log groups created

---

## Phase 3 — CI/CD Stack

**CF Stack:** `vcomm-poc-cicd` → `cicd/cicd-stack.yaml`

### What it creates
- CodeBuild project: `vcomm-poc-frontend-build`  
  Source: CodeCommit `vcomm-ai-agentcore-poc` → `ui-frontend/buildspec.yml`  
  Builds x86 image, tags with `$CODEBUILD_BUILD_ID`, pushes to ECR, deploys to ECS
- CodeBuild project: `vcomm-poc-backend-build`  
  Source: CodeCommit `vcomm-ai-agentcore-poc` → `agentcore-be/buildspec.yml`  
  Builds **ARM64** image, tags with `$CODEBUILD_BUILD_ID`, pushes to ECR
- S3 artifacts bucket: `vcomm-poc-codebuild-artifacts-095128162384`

### Pre-checks
- [ ] Verify `buildspec.yml` uses `$CODEBUILD_BUILD_ID` not `latest`
- [ ] Verify buildspec uses CloudFormation exports for subnet IDs (no hardcoded IDs)
- [ ] Verify backend buildspec uses `--platform linux/arm64`

### Deploy
```bash
aws cloudformation create-stack \
  --stack-name vcomm-poc-cicd \
  --template-body file://cicd/cicd-stack.yaml \
  --parameters \
    ParameterKey=ProjectName,ParameterValue=vcomm \
    ParameterKey=Environment,ParameterValue=poc \
    ParameterKey=AppStackName,ParameterValue=vcomm-poc-app \
    ParameterKey=VPCStackName,ParameterValue=vcomm-poc-vpc \
    ParameterKey=CodeRepositoryName,ParameterValue=vcomm-ai-agentcore-poc \
  --capabilities CAPABILITY_NAMED_IAM \
  --region us-east-1

aws cloudformation wait stack-create-complete --stack-name vcomm-poc-cicd --region us-east-1
```

### Verify
- [ ] Stack status = `CREATE_COMPLETE`
- [ ] Both CodeBuild projects visible in console
- [ ] CodeBuild IAM roles have ECR push + ECS update permissions
- [ ] Subnets sourced from CF exports (not hardcoded)

---

## Phase 4 — Secrets Manager Setup

### Secrets to create in `095128162384` / `us-east-1`

| Secret Name | Content |
|---|---|
| `vcomm/app-config` | Model params, MCP pool, session TTL, DynamoDB config, out-of-scope patterns |
| `vcomm/playbook` | Table definitions, driver behavior model, severity weights, analytics rules, driver_names |
| `vcomm/prompts` | System prompt sections, refusal template, Hebrew/RTL config |

### Generate and upload
```bash
cd agentcore-be

# Generate templates
python scripts/generate_app_config.py -o scripts/output/app-config.json
python scripts/convert_playbooks.py -o scripts/output/playbook.json
python scripts/generate_prompts_secret.py -o scripts/output/prompts.json

# Dry run first
python scripts/setup_secrets_manager.py --input-dir scripts/output --dry-run --region us-east-1

# Upload
python scripts/setup_secrets_manager.py --input-dir scripts/output --region us-east-1
```

### Verify
- [ ] 3 secrets exist in Secrets Manager us-east-1
- [ ] `vcomm/app-config` → `MODEL_ID` = `anthropic.claude-sonnet-4-20250514-v1:0`
- [ ] `vcomm/app-config` → DynamoDB `cross_account_role_arn` set (see Phase 5)
- [ ] No hardcoded AWS access keys in secrets

---

## Phase 5 — DynamoDB Cross-Account Access

**Source account:** 610019588209 (DynamoDB tables)  
**POC account:** 095128162384 (AgentCore runtime)

### 14 DynamoDB Tables (us-east-1, account 610019588209)
```
FC_Vehicle_red_light_agg          FC_Vehicle_drive_agg
FC_Vehicle_dangerous_app_agg      FC_Vehicle_over_speeding_agg
FC_Vehicle_stop_sign_agg          FC_Harsh_turn_maneuvers_agg
FC_Line_passing_agg               FC_Vehicle_Curve_speeding_agg
FC_Vehicle_No_entry_Signs_violation_detection_agg
FC_Vehicle_No_Left_Turn_violation_detection_agg
FC_Vehicle_No_Right_Turn_violation_detection_agg
FC_Vehicle_No_Left_UTurn_violation_detection_agg
FC_Vehicle_No_Right_UTurn_violation_detection_agg
FC_Harsh_braking_agg
```

### Steps

**In account 610019588209 (source):**
- [ ] Create IAM role `vcomm-poc-dynamodb-cross-account-role`  
  Trust: `sts:AssumeRole` from `arn:aws:iam::095128162384:root`  
  Policy: `dynamodb:GetItem`, `dynamodb:Query`, `dynamodb:Scan`, `dynamodb:BatchGetItem` on all 14 FC_* tables

**In account 095128162384 (POC):**
- [ ] Verify AgentCore execution role has `sts:AssumeRole` on the cross-account role ARN
- [ ] Update `vcomm/app-config` secret with `cross_account_role_arn`

### Test connectivity
```bash
aws sts assume-role \
  --role-arn arn:aws:iam::610019588209:role/vcomm-poc-dynamodb-cross-account-role \
  --role-session-name test \
  --region us-east-1

# Then test DynamoDB access with assumed credentials
aws dynamodb describe-table --table-name FC_Vehicle_drive_agg \
  --region us-east-1
```

- [ ] STS assume-role succeeds
- [ ] DynamoDB describe-table succeeds from POC account
- [ ] All 14 tables accessible

---

## Phase 6 — Frontend Build & Deploy

### Pre-checks
- [ ] `ui-frontend/buildspec.yml` uses `$CODEBUILD_BUILD_ID` tag (not `latest`)
- [ ] ECS task definition uses ALB **private IP** for backend URL (not public DNS)
- [ ] CloudWatch log group `/ecs/vcomm-poc-frontend` configured in task def
- [ ] `BEDROCK_MODEL_ID` = `anthropic.claude-sonnet-4-20250514-v1:0`
- [ ] No hardcoded AWS access key/secret in code or env vars

### Run CodeBuild
```bash
aws codebuild start-build \
  --project-name vcomm-poc-frontend-build \
  --region us-east-1
```

### Monitor
```bash
# Build logs
aws logs tail /aws/codebuild/vcomm-poc-frontend-build --follow --region us-east-1
```

### Verify
- [ ] Build status = `SUCCEEDED`
- [ ] Image in ECR tagged with build_id (not latest)
- [ ] ECS service `vcomm-poc-frontend-service` running (desired=1, running=1)
- [ ] ECS task in private subnet (10.145.16.x or 10.145.17.x)
- [ ] ALB health check passes for frontend target group
- [ ] Streamlit UI accessible at ALB DNS on port 80
- [ ] CloudWatch logs flowing to `/ecs/vcomm-poc-frontend`

---

## Phase 7 — Backend Build & AgentCore Runtime Deploy

### Pre-checks
- [ ] `agentcore-be/buildspec.yml` uses `--platform linux/arm64`
- [ ] `agentcore-be/buildspec.yml` uses `$CODEBUILD_BUILD_ID` tag
- [ ] `agentcore-be/Dockerfile` base image is ARM64-compatible
- [ ] `BEDROCK_MODEL_ID` = `anthropic.claude-sonnet-4-20250514-v1:0` in env
- [ ] No hardcoded access keys — uses instance profile / task role
- [ ] CloudWatch log group `/aws/agentcore/vcomm-poc-backend` exists

### Run CodeBuild
```bash
aws codebuild start-build \
  --project-name vcomm-poc-backend-build \
  --region us-east-1
```

### Monitor
```bash
aws logs tail /aws/codebuild/vcomm-poc-backend-build --follow --region us-east-1
```

### Verify build
- [ ] Build = `SUCCEEDED`
- [ ] ARM64 image in ECR `vcomm-backend` with build_id tag

### Create AgentCore Runtime (AWS Console — CLI not fully supported)
1. **Bedrock Console** → AgentCore → Runtimes → **Create Runtime**
2. Settings:
   - Name: `vcomm-poc-agentcore-runtime`
   - Container image: `095128162384.dkr.ecr.us-east-1.amazonaws.com/vcomm-backend:<build_id>`
   - Execution role: ARN from app-stack output `AgentCoreExecutionRoleArn`
   - Architecture: **ARM64**
   - Ports: 8080 (main), 8000 (health)
   - **AZ selection: use1-az1, use1-az2, use1-az4 ONLY**
3. Create → wait for status = **Active**
4. Copy **Runtime ARN**

### Verify runtime
```bash
aws bedrock-agentcore get-agent-runtime \
  --agent-runtime-id <runtime-id> \
  --region us-east-1
```
- [ ] Runtime status = `Active`
- [ ] Runtime ARN noted for Phase 8

---

## Phase 8 — Wire Frontend → AgentCore Runtime

### Update ECS task definition
- [ ] Set env var `AGENT_RUNTIME_ARN` = Runtime ARN from Phase 7
- [ ] Set `AWS_DEFAULT_REGION` = `us-east-1`
- [ ] Backend URL uses ALB private IP (not public DNS) — ALB SG allows ECS SG inbound
- [ ] Register new task definition revision

### Force ECS redeployment
```bash
aws ecs update-service \
  --cluster vcomm-poc-cluster \
  --service vcomm-poc-frontend-service \
  --force-new-deployment \
  --region us-east-1
```

### Verify
- [ ] New ECS task running with updated env vars
- [ ] ECS task can call AgentCore runtime ARN
- [ ] ECS task role has `bedrock-agentcore:InvokeAgentRuntime` permission

---

## Phase 9 — E2E Testing & Validation

### Architecture route under test
```
Browser → ALB (public) → ECS Frontend (private subnet)
                       → ALB /chat → AgentCore Runtime (ARM64)
                                   → Bedrock Claude Sonnet 4
                                   → DynamoDB (cross-account STS)
```

### Tests
```bash
ALB_URL=$(aws cloudformation describe-stacks \
  --stack-name vcomm-poc-app --region us-east-1 \
  --query 'Stacks[0].Outputs[?OutputKey==`LoadBalancerURL`].OutputValue' \
  --output text)

# Health check
curl ${ALB_URL}/health

# Chat route (direct API test)
curl -X POST ${ALB_URL}/chat \
  -H "Content-Type: application/json" \
  -d '{"question": "Show me top 5 drivers by violations this week", "conversation_history": {}}'

# Frontend UI
open ${ALB_URL}/
```

### CloudWatch validation
```bash
# Frontend logs
aws logs tail /ecs/vcomm-poc-frontend --region us-east-1 --since 30m --follow

# AgentCore backend logs
aws logs tail /aws/agentcore/vcomm-poc-backend --region us-east-1 --since 30m --follow
```

### Checklist
- [ ] `/health` returns 200
- [ ] `/chat` returns answer from DynamoDB data
- [ ] Frontend Streamlit UI loads in browser
- [ ] Chat from UI returns fleet safety answer (Hebrew or English)
- [ ] Frontend CW logs show request + AgentCore invocation
- [ ] Backend CW logs show tool calls + DynamoDB queries
- [ ] Cross-account DynamoDB STS assume-role visible in logs
- [ ] No hardcoded credentials in any log output
- [ ] Run validation harness:
  ```bash
  cd validation
  python validation_harness.py --questions questions.json --limit 5
  ```
- [ ] Validation pass rate acceptable

---

## Naming Verification (post-changes)

| Item | Value | Status |
|---|---|---|
| Customer name | `vcomm` | ✓ |
| Environment | `poc` | ✓ |
| Region | `us-east-1` | ✓ |
| VPC CIDR | `10.145.16.0/20` | ✓ |
| CodeCommit repo | `vcomm-ai-agentcore-poc` | ✓ |
| ECR frontend | `vcomm-frontend` | ✓ |
| ECR backend | `vcomm-backend` | ✓ |
| ECS cluster | `vcomm-poc-cluster` | ✓ |
| AgentCore runtime | `vcomm-poc-agentcore-runtime` | pending Phase 7 |
| Python modules | `vcomm_agent`, `vcomm_common` | ✓ |
| CF stacks | `vcomm-poc-vpc`, `vcomm-poc-app`, `vcomm-poc-cicd` | pending |
| Image tags | `$CODEBUILD_BUILD_ID` (no latest) | to verify |
| Model ID | `anthropic.claude-sonnet-4-20250514-v1:0` | to verify |

---

## Constraints Summary

| Constraint | Detail |
|---|---|
| No VPC peering | ✓ removed |
| No RDS | ✓ removed |
| No LanceDB / S3 vector store | ✓ removed — DynamoDB only |
| AgentCore AZs | use1-az1, use1-az2, use1-az4 ONLY |
| Backend arch | ARM64 mandatory |
| Image tags | build_id, never latest |
| 1 NAT Gateway | public subnet only |
| 1 private RTB | all 4 private subnets share it |
| ALB | internet-facing, HTTP port 80 |
| Credentials | IAM roles only — no access key/secret in code |
| Model | `anthropic.claude-sonnet-4-20250514-v1:0` |
