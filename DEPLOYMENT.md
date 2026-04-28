# Vcomm AWS Deployment Guide

Complete deployment guide for the Vcomm Financial Assistant on AWS infrastructure.

## Architecture Overview

The deployment architecture consists of:

```
Internet
   ↓
Application Load Balancer (Internet-Facing)
   ├─ / → ECS Fargate (Streamlit Frontend)
   └─ /chat, /health, /sessions/* → AWS Bedrock AgentCore Runtime
           ↓
   Backend Container (ARM64 - Strands Agents SDK)
           ↓
   AWS Bedrock Claude + S3 Data Sources
```

### Components

1. **VPC Infrastructure**
   - VPC with public and private subnets across 2 AZs
   - NAT Gateway for private subnet internet access
   - Security groups for ALB, ECS, and AgentCore

2. **Application Load Balancer (ALB)**
   - Internet-facing load balancer
   - Routes traffic to frontend (ECS) and backend (AgentCore Runtime)
   - HTTP/HTTPS support

3. **Frontend (ECS Fargate)**
   - Streamlit UI running in Docker containers
   - Deployed in private subnets
   - Auto-scaling capabilities

4. **Backend (AWS Bedrock AgentCore)**
   - AI processing with AWS Bedrock AgentCore Runtime
   - ARM64 container with Strands Agents SDK
   - Managed serverless runtime for agent execution

5. **Storage (S3)**
   - LanceDB vector storage
   - Conversation results
   - Custom data sources

6. **Logging (CloudWatch)**
   - Frontend logs: `/ecs/vcomm-poc-frontend`
   - Backend logs: `/aws/vendedlogs/bedrock-agentcore/runtime/APPLICATION_LOGS/lakePocAgentcoreRuntime-*`
   - 7-day retention policy

## Prerequisites

- AWS Account with appropriate permissions
- AWS CLI configured (`aws configure`)
- Docker installed and running
- Access to AWS Bedrock in us-east-1
- Git for repository management

## Deployment Steps

### 1. Deploy VPC Stack

```bash
# Set your AWS profile (if needed)
export AWS_PROFILE=vcomm-dev

# Deploy VPC infrastructure
cd infrastructure
aws cloudformation create-stack \
  --stack-name vcomm-poc-vpc \
  --template-body file://vpc-stack.yaml \
  --parameters \
    ParameterKey=ProjectName,ParameterValue=vcomm \
    ParameterKey=Environment,ParameterValue=poc \
    ParameterKey=VpcCIDR,ParameterValue=10.145.16.0/20 \
  --region us-east-1

# Wait for stack creation
aws cloudformation wait stack-create-complete \
  --stack-name vcomm-poc-vpc \
  --region us-east-1
```

### 2. Deploy Application Stack

```bash
# Deploy app infrastructure (ALB, ECS, AgentCore, ECR, S3, IAM)
aws cloudformation create-stack \
  --stack-name vcomm-poc-app \
  --template-body file://app-stack.yaml \
  --parameters \
    ParameterKey=ProjectName,ParameterValue=vcomm \
    ParameterKey=Environment,ParameterValue=poc \
    ParameterKey=VPCStackName,ParameterValue=vcomm-poc-vpc \
  --capabilities CAPABILITY_NAMED_IAM \
  --region us-east-1

# Wait for stack creation
aws cloudformation wait stack-create-complete \
  --stack-name vcomm-poc-app \
  --region us-east-1
```

### 3. Upload Data to S3

Upload your financial data to the custom datasources bucket:

```bash
# Get bucket name from CloudFormation outputs
BUCKET_NAME=$(aws cloudformation describe-stacks \
  --stack-name vcomm-poc-app \
  --region us-east-1 \
  --query 'Stacks[0].Outputs[?OutputKey==`CustomDatasourcesBucketName`].OutputValue' \
  --output text)

echo "Data bucket: $BUCKET_NAME"

# Upload your data files
aws s3 sync ./data/ s3://${BUCKET_NAME}/data/ --region us-east-1
```

**Expected file structure:**
- `accounts.csv` - Chart of accounts
- `transactions.csv` - Transaction history
- `trial_balances.csv` - Trial balance data
- `account_subtypes.csv` - Account classifications

### 4. Deploy Frontend (Streamlit on ECS)

```bash
# Get ECR repository URI
FRONTEND_ECR=$(aws cloudformation describe-stacks \
  --stack-name vcomm-poc-app \
  --region us-east-1 \
  --query 'Stacks[0].Outputs[?OutputKey==`FrontendECRRepositoryUri`].OutputValue' \
  --output text)

# Authenticate Docker to ECR
aws ecr get-login-password --region us-east-1 | \
  docker login --username AWS --password-stdin ${FRONTEND_ECR}

# Build and push frontend image
cd s3-ui-fe
docker build -t ${FRONTEND_ECR}:latest .
docker push ${FRONTEND_ECR}:latest

# Create ECS task definition
aws ecs register-task-definition \
  --cli-input-json file://ecs-task-definition.json \
  --region us-east-1

# Create ECS service
ECS_CLUSTER=$(aws cloudformation describe-stacks \
  --stack-name vcomm-poc-app \
  --region us-east-1 \
  --query 'Stacks[0].Outputs[?OutputKey==`ECSClusterName`].OutputValue' \
  --output text)

TARGET_GROUP=$(aws cloudformation describe-stacks \
  --stack-name vcomm-poc-app \
  --region us-east-1 \
  --query 'Stacks[0].Outputs[?OutputKey==`FrontendTargetGroupArn`].OutputValue' \
  --output text)

PRIVATE_SUBNETS=$(aws cloudformation describe-stacks \
  --stack-name vcomm-poc-vpc \
  --region us-east-1 \
  --query 'Stacks[0].Outputs[?OutputKey==`PrivateAppSubnets`].OutputValue' \
  --output text)

SECURITY_GROUP=$(aws cloudformation describe-stacks \
  --stack-name vcomm-poc-app \
  --region us-east-1 \
  --query 'Stacks[0].Outputs[?OutputKey==`ECSSecurityGroupId`].OutputValue' \
  --output text)

aws ecs create-service \
  --cluster ${ECS_CLUSTER} \
  --service-name vcomm-poc-frontend-service \
  --task-definition vcomm-poc-frontend:1 \
  --desired-count 1 \
  --launch-type FARGATE \
  --network-configuration "awsvpcConfiguration={subnets=[${PRIVATE_SUBNETS}],securityGroups=[${SECURITY_GROUP}],assignPublicIp=DISABLED}" \
  --load-balancers "targetGroupArn=${TARGET_GROUP},containerName=vcomm-frontend,containerPort=8501" \
  --health-check-grace-period-seconds 60 \
  --region us-east-1
```

### 5. Deploy Backend (AWS Bedrock AgentCore)

⚠️ **Important: AgentCore requires ARM64 architecture**

```bash
# Get ECR repository URI for backend
BACKEND_ECR=$(aws cloudformation describe-stacks \
  --stack-name vcomm-poc-app \
  --region us-east-1 \
  --query 'Stacks[0].Outputs[?OutputKey==`BackendECRRepositoryUri`].OutputValue' \
  --output text)

# Build and push backend ARM64 image
cd ../agentcore-be
export DOCKER_BUILDKIT=0
docker build --platform linux/arm64 -t ${BACKEND_ECR}:latest .
docker push ${BACKEND_ECR}:latest

# Get AgentCore role ARN
AGENTCORE_ROLE=$(aws cloudformation describe-stacks \
  --stack-name vcomm-poc-app \
  --region us-east-1 \
  --query 'Stacks[0].Outputs[?OutputKey==`AgentCoreExecutionRoleArn`].OutputValue' \
  --output text)

echo "Backend image pushed to: ${BACKEND_ECR}:latest"
echo "AgentCore Role: ${AGENTCORE_ROLE}"
echo ""
echo "Next steps:"
echo "1. Go to AWS Bedrock Console → AgentCore → Runtimes"
echo "2. Create a new AgentCore Runtime with:"
echo "   - Name: vcomm-poc-agentcore-runtime"
echo "   - Container Image: ${BACKEND_ECR}:latest"
echo "   - Execution Role: ${AGENTCORE_ROLE}"
echo "   - Architecture: ARM64"
echo "   - Ports: 8080 (main), 8000 (secondary)"
echo "3. Note the Runtime ARN for the frontend configuration"
```

**Manual AgentCore Setup (AWS Console):**

Since AgentCore Runtime creation is not fully supported via CLI, complete these steps in the AWS Console:

1. Navigate to **AWS Bedrock** → **AgentCore** → **Runtimes**
2. Click **Create Runtime**
3. Configure:
   - **Runtime name**: `vcomm-poc-agentcore-runtime`
   - **Container image**: Use the ECR URI from above
   - **Execution role**: Use the role ARN from above
   - **Architecture**: ARM64
   - **Port**: 8080 (main), 8000 (health check)
4. Click **Create**
5. Copy the **Runtime ARN** for use in the frontend configuration

### 6. Get Application URL

```bash
# Get ALB DNS name
ALB_URL=$(aws cloudformation describe-stacks \
  --stack-name vcomm-poc-app \
  --region us-east-1 \
  --query 'Stacks[0].Outputs[?OutputKey==`LoadBalancerURL`].OutputValue' \
  --output text)

echo "Application URL: ${ALB_URL}"
echo "Frontend: ${ALB_URL}/"
echo "Backend API: ${ALB_URL}/chat"
```

## Testing the Deployment

### Test Backend API

```bash
# Test the chat endpoint
curl -X POST ${ALB_URL}/chat \
  -H "Content-Type: application/json" \
  -d '{"question": "What is the current cash balance?", "conversation_history": {}}'
```

### Access Frontend

Open your browser and navigate to the ALB URL to access the Streamlit interface.

## Monitoring and Logs

### View AgentCore Backend Logs

```bash
# List AgentCore log groups
aws logs describe-log-groups \
  --log-group-name-prefix /aws/vendedlogs/bedrock-agentcore/runtime \
  --region us-east-1

# Tail AgentCore logs (replace with your actual runtime ID)
aws logs tail /aws/vendedlogs/bedrock-agentcore/runtime/APPLICATION_LOGS/lakePocAgentcoreRuntime-* \
  --region us-east-1 \
  --follow

# View recent logs
aws logs tail /aws/vendedlogs/bedrock-agentcore/runtime/APPLICATION_LOGS/lakePocAgentcoreRuntime-* \
  --region us-east-1 \
  --since 1h
```

### View Frontend Logs

```bash
# Tail ECS logs
aws logs tail /ecs/vcomm-poc-frontend \
  --region us-east-1 \
  --follow

# View recent logs
aws logs tail /ecs/vcomm-poc-frontend \
  --region us-east-1 \
  --since 1h
```

### Monitor ECS Service

```bash
# Check service status
aws ecs describe-services \
  --cluster ${ECS_CLUSTER} \
  --services vcomm-poc-frontend-service \
  --region us-east-1
```

### Monitor AgentCore Runtime

```bash
# Check AgentCore Runtime status via AWS Console
# Navigate to: AWS Bedrock → AgentCore → Runtimes
# Or use AWS CLI to describe the runtime:
aws bedrock-agent-runtime get-agent-runtime \
  --runtime-id <your-runtime-id> \
  --region us-east-1
```

## Updating the Application

### Update Frontend

```bash
# Rebuild and push new image
cd s3-ui-fe
docker build -t ${FRONTEND_ECR}:latest .
docker push ${FRONTEND_ECR}:latest

# Force new deployment
aws ecs update-service \
  --cluster ${ECS_CLUSTER} \
  --service vcomm-poc-frontend-service \
  --force-new-deployment \
  --region us-east-1
```

### Update Backend

```bash
# Rebuild and push new ARM64 image
cd agentcore-be
docker build --platform linux/arm64 -t ${BACKEND_ECR}:latest .
docker push ${BACKEND_ECR}:latest

# Update AgentCore Runtime via AWS Console:
# 1. Go to AWS Bedrock → AgentCore → Runtimes
# 2. Select your runtime
# 3. Click "Update runtime"
# 4. The new image will be pulled automatically on next invocation
```

## Cleanup

To remove all resources:

```bash
# Delete ECS service
aws ecs delete-service \
  --cluster ${ECS_CLUSTER} \
  --service vcomm-poc-frontend-service \
  --force \
  --region us-east-1

# Delete AgentCore Runtime via AWS Console:
# Go to AWS Bedrock → AgentCore → Runtimes → Delete runtime

# Delete application stack
aws cloudformation delete-stack \
  --stack-name vcomm-poc-app \
  --region us-east-1

# Wait for deletion
aws cloudformation wait stack-delete-complete \
  --stack-name vcomm-poc-app \
  --region us-east-1

# Delete VPC stack
aws cloudformation delete-stack \
  --stack-name vcomm-poc-vpc \
  --region us-east-1

aws cloudformation wait stack-delete-complete \
  --stack-name vcomm-poc-vpc \
  --region us-east-1

# Empty and delete S3 buckets manually if needed
```

## Troubleshooting

### AgentCore Runtime Errors

If you encounter errors from AgentCore:
1. Check AgentCore logs in CloudWatch under `/aws/vendedlogs/bedrock-agentcore/`
2. Verify AgentCore execution role has proper IAM permissions
3. Ensure container image is ARM64 architecture
4. Verify container exposes port 8080 and responds to health checks

### ECS Tasks Not Starting

If ECS tasks fail to start:
1. Check ECS service events for error messages
2. Verify ECR image was pushed successfully
3. Check CloudWatch logs for container errors
4. Ensure task definition has correct IAM roles

### No Data Returned

If queries return "No records found":
1. Verify data files are uploaded to S3
2. Check AgentCore environment variable `DATA_SOURCE_BUCKET`
3. Verify S3 bucket permissions in IAM role
4. Check data file formats (CSV with correct headers)

## Cost Optimization

- **ECS**: Use Fargate Spot for non-production environments
- **AgentCore**: Monitor runtime usage and adjust container resources
- **S3**: Enable lifecycle policies for old data
- **CloudWatch**: Reduce log retention period if needed
- **NAT Gateway**: Consider NAT instances for dev/test environments

## Security Considerations

- ALB is internet-facing; consider adding WAF rules
- ECS tasks run in private subnets
- AgentCore runtime has minimal IAM permissions (principle of least privilege)
- S3 buckets have encryption enabled
- AgentCore runtime is managed and isolated by AWS Bedrock

## Support

For issues or questions:
- Check CloudWatch logs first
- Review AWS CloudFormation events for deployment issues
- Verify all prerequisites are met
- Ensure AWS Bedrock access is enabled in us-east-1
