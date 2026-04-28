#!/usr/bin/env bash
# Tail CloudWatch logs for frontend and AgentCore backend
# Usage: ./tests/check_logs.sh [minutes_back]

REGION="us-east-1"
MINS="${1:-10}"
START_MS=$(( ($(date +%s) - MINS * 60) * 1000 ))

echo "=== Frontend logs (/ecs/vcomm-poc-frontend) last ${MINS}m ==="
aws logs filter-log-events \
  --log-group-name /ecs/vcomm-poc-frontend \
  --region $REGION \
  --start-time $START_MS \
  --query 'events[*].message' \
  --output text 2>&1 | tail -50

echo ""
echo "=== AgentCore vended logs (last ${MINS}m) ==="
BACKEND_GROUP=$(aws logs describe-log-groups \
  --log-group-name-prefix "/aws/vendedlogs/bedrock-agentcore/runtime/APPLICATION_LOGS" \
  --region $REGION \
  --query 'logGroups[0].logGroupName' --output text 2>/dev/null || echo "")

if [ -n "$BACKEND_GROUP" ] && [ "$BACKEND_GROUP" != "None" ]; then
  aws logs filter-log-events \
    --log-group-name "$BACKEND_GROUP" \
    --region $REGION \
    --start-time $START_MS \
    --query 'events[*].message' \
    --output text 2>&1 | tail -50
else
  echo "No AgentCore vended log group found yet (runtime may not have received traffic)"
fi
