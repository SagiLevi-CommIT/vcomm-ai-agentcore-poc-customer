# 🚀 Vcomm POC - Quick Reference

## 🌐 Access URL
```
http://vcomm-poc-alb-65374289.us-east-1.elb.amazonaws.com/
```

## 🔑 Key Resources

| Resource | Value |
|----------|-------|
| **Region** | us-east-1 |
| **Account** | 050348099257 |
| **VPC ID** | vpc-0f677a67b96a7d633 |
| **ALB DNS** | vcomm-poc-alb-65374289.us-east-1.elb.amazonaws.com |
| **AgentCore ARN** | arn:aws:bedrock-agentcore:us-east-1:050348099257:runtime/vcommpocbackend-W4A0wz85V2 |
| **ECS Cluster** | vcomm-poc-cluster |
| **ECS Service** | vcomm-poc-frontend-service |

## 📊 Quick Commands

### Check Frontend Status
```bash
aws ecs describe-services \
  --cluster vcomm-poc-cluster \
  --services vcomm-poc-frontend-service \
  --region us-east-1 \
  --query 'services[0].{Status:status,Running:runningCount,Desired:desiredCount}'
```

### View Frontend Logs
```bash
aws logs tail /ecs/vcomm-poc-frontend --since 10m --region us-east-1 --follow
```

### View Backend Logs
```bash
aws logs tail /aws/agentcore/vcomm-poc-backend --since 10m --region us-east-1 --follow
```

### Test ALB
```bash
curl http://vcomm-poc-alb-65374289.us-east-1.elb.amazonaws.com/
```

### Check Target Health
```bash
aws elbv2 describe-target-health \
  --target-group-arn arn:aws:elasticloadbalancing:us-east-1:050348099257:targetgroup/vcomm-poc-frontend-tg/ef6ebfae3f7491d7 \
  --region us-east-1
```

### Restart Frontend Service
```bash
aws ecs update-service \
  --cluster vcomm-poc-cluster \
  --service vcomm-poc-frontend-service \
  --force-new-deployment \
  --region us-east-1
```

## 🐳 Docker Commands

### Rebuild & Deploy Frontend
```bash
cd /root/git-source/customers/vcomm/vcomm-ai-poc/s3-ui-fe

# Build
docker build -t 050348099257.dkr.ecr.us-east-1.amazonaws.com/vcomm-frontend:latest .

# Push
docker push 050348099257.dkr.ecr.us-east-1.amazonaws.com/vcomm-frontend:latest

# Deploy
aws ecs update-service \
  --cluster vcomm-poc-cluster \
  --service vcomm-poc-frontend-service \
  --force-new-deployment \
  --region us-east-1
```

### Rebuild & Deploy Backend (ARM64)
```bash
cd /root/git-source/customers/vcomm/vcomm-ai-poc/agentcore-be

# Build ARM64
docker build --platform linux/arm64 \
  -t 050348099257.dkr.ecr.us-east-1.amazonaws.com/vcomm-backend:latest .

# Push
docker push 050348099257.dkr.ecr.us-east-1.amazonaws.com/vcomm-backend:latest

# Note: AgentCore Runtime will auto-pull on next invocation
```

## 📝 Log Groups
- Frontend: `/ecs/vcomm-poc-frontend`
- Backend: `/aws/agentcore/vcomm-poc-backend`

## 🔒 Security Groups
- ALB: `sg-0eaffc98762cacf84` (allows 0.0.0.0/0:80,443)
- ECS Tasks: `sg-0fbecd3c530b73a13` (allows ALB traffic)

## ⚠️ Important Notes
1. **ARM64 Required:** Backend MUST be built with `--platform linux/arm64`
2. **boto3 Service Name:** Use `bedrock-agentcore` not `bedrock-agentcore-runtime`
3. **Model ID:** Always use `anthropic.claude-sonnet-4-20250514-v1:0`
4. **Browser Access:** If blocked, try mobile hotspot or VPN (local network issue)

## 📚 Documentation Files
- `DEPLOYMENT_SUCCESS.md` - Full deployment details
- `README.md` - Project overview
- `DEPLOYMENT.md` - Deployment procedures
- `AWS-NAMING-CONVENTION.md` - Naming standards
