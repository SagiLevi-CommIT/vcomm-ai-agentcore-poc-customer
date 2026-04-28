# vcomm AI - AgentCore Implementation
This implementation follows the AWS Bedrock AgentCore pattern with Strands Agents SDK.
## Architecture

```
Frontend (Streamlit on ECS Fargate)
  ↓
AWS Bedrock AgentCore Runtime
  ↓
Backend Container (Strands Agents SDK - ARM64)
  ↓
AWS Bedrock Claude 3.5 Sonnet v2
```

## Key Components

### Backend (`agentcore-backend/`)
- **agent.py**: Strands Agents SDK implementation with streaming support
- **Dockerfile**: ARM64-compatible container for AgentCore Runtime
- **requirements.txt**: bedrock-agentcore, strands-agents, boto3

### Frontend (`agentcore-frontend/`)
- **frontend.py**: Streamlit UI that calls AgentCore Runtime
- **Dockerfile**: Standard x86/ARM container for ECS
- **requirements.txt**: streamlit, boto3

### Infrastructure (`infrastructure/`)
- **vpc-stack.yaml**: VPC, subnets, security groups
- **app-stack.yaml**: ALB, ECS cluster, services, task definitions
- Existing infrastructure can be reused

## Important Notes

### ARM64 Requirement
⚠️ **Amazon Bedrock AgentCore requires ARM64 architecture for all deployed agents.**

The backend Docker image MUST be built with:
```bash
docker build --platform linux/arm64 -t backend:arm64 .
```

### AgentCore Runtime Configuration
The runtime must be configured in AWS Console with:
- Container image: ECR URI with ARM64 image
- Execution role: `vcomm-poc-agentcore-role` with trust policy for `bedrock-agentcore.amazonaws.com`
- Ports: 8080 (main), 8000 (secondary)

### IAM Roles

**AgentCore Runtime Role** (`vcomm-poc-agentcore-role`):
- Trust policy: `bedrock-agentcore.amazonaws.com`
- Permissions: AmazonBedrockFullAccess, CloudWatchLogsFullAccess, ECR access

**ECS Task Role**:
- Permissions: `bedrock-agentcore:InvokeAgentRuntime` on runtime ARN
- AmazonBedrockFullAccess

## Deployment

### 1. Build and Push Backend (ARM64)
```bash
cd agentcore-backend
docker build --platform linux/arm64 -t vcomm-agentcore-backend:arm64 .
docker tag vcomm-agentcore-backend:arm64 095128162384.dkr.ecr.us-east-1.amazonaws.com/vcomm-backend:arm64
docker push 095128162384.dkr.ecr.us-east-1.amazonaws.com/vcomm-backend:arm64
```

### 2. Update AgentCore Runtime in AWS Console
- Go to Bedrock → AgentCore Runtimes
- Select your runtime
- Update container image to: `095128162384.dkr.ecr.us-east-1.amazonaws.com/vcomm-backend:arm64`
- Save and wait for "Active" status

### 3. Build and Push Frontend
```bash
cd agentcore-frontend
docker build -t vcomm-agentcore-frontend:latest .
docker tag vcomm-agentcore-frontend:latest 095128162384.dkr.ecr.us-east-1.amazonaws.com/vcomm-frontend:latest
docker push 095128162384.dkr.ecr.us-east-1.amazonaws.com/vcomm-frontend:latest
```

### 4. Update ECS Service
```bash
aws ecs update-service \
  --cluster vcomm-poc-cluster \
  --service vcomm-poc-frontend-service \
  --force-new-deployment \
  --region us-east-1
```

## Testing

### Frontend URL
```
http://vcomm-poc-alb-1870482954.us-east-1.elb.amazonaws.com
```

### Monitor Logs
```bash
# AgentCore Runtime logs
aws logs tail /aws/vendedlogs/bedrock-agentcore/runtime/APPLICATION_LOGS/lakePocAgentcoreRuntime-stgmRv9E5Y \
  --region us-east-1 --follow

# Frontend logs
aws logs tail /ecs/vcomm-poc-frontend --region us-east-1 --follow
```

## Key Differences from Previous Implementation

1. **Backend Framework**: Using Strands Agents SDK instead of FastAPI
2. **Architecture**: ARM64 required for AgentCore compatibility
3. **Response Pattern**: Streaming async responses with `yield`
4. **Deployment**: AgentCore Runtime managed by AWS (not Lambda or ECS)

## References

- [AWS Bedrock AgentCore Documentation](https://docs.aws.amazon.com/bedrock/)
- [Getting Started with AgentCore - Part 1](https://dev.to/arunksingh16/getting-started-with-aws-bedrock-agentcore-part-1-4pi4)
- [Strands Agents SDK](https://github.com/strands-ai/strands)

## Environment Variables

### Backend (AgentCore Runtime)
- `AWS_REGION`: us-east-1
- `MODEL_ID`: us.anthropic.claude-3-5-sonnet-20241022-v2:0

### Frontend (ECS)
- `AWS_REGION`: us-east-1
- `AGENT_RUNTIME_ARN`: arn:aws:bedrock-agentcore:us-east-1:095128162384:runtime/lakePocAgentcoreRuntime-stgmRv9E5Y
- `QUALIFIER`: DEFAULT
