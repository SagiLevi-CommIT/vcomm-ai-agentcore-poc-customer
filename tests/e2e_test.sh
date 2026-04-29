#!/usr/bin/env bash
# E2E test: ALB -> ECS Frontend -> AgentCore -> Bedrock -> DynamoDB
# Usage: ./tests/e2e_test.sh [ALB_URL]

set -euo pipefail

ALB="${1:-https://vcommapp.com}"
REGION="us-east-1"
PASS=0; FAIL=0
# AgentCore runtimeSessionId requires min 33 chars
SID_EN1="e2e-test-english-fleet-$(date +%s)-001"
SID_HE1="e2e-test-hebrew-fleet-$(date +%s)-001"
SID_EN2="e2e-test-english-score-$(date +%s)-002"

green() { echo -e "\033[32m✅ $*\033[0m"; }
red()   { echo -e "\033[31m❌ $*\033[0m"; }
info()  { echo -e "\033[34mℹ️  $*\033[0m"; }

check() {
  local name="$1" result="$2" expected="$3"
  if echo "$result" | grep -q "$expected"; then
    green "$name"
    ((PASS++)) || true
  else
    red "$name — got: $(echo "$result" | head -1)"
    ((FAIL++)) || true
  fi
}

echo ""
info "ALB: $ALB"
echo "=================================================="

# 0. HTTP → HTTPS redirect
info "TEST 0: HTTP redirects to HTTPS (ALB port 80 → 301)"
HTTP_BASE=$(echo "$ALB" | sed 's|^https://|http://|')
R=$(curl -s -o /dev/null -w "%{http_code}" --max-time 10 -L "$HTTP_BASE/health")
R_REDIR=$(curl -s -o /dev/null -w "%{http_code}" --max-time 10 --no-location "$HTTP_BASE/health")
check "HTTP 301 redirect present" "$R_REDIR" "301"
check "After redirect reaches HTTPS health" "$R" "200"

# 1. Frontend root
info "TEST 1: Frontend root /"
R=$(curl -s -o /dev/null -w "%{http_code}" --max-time 15 "$ALB/")
check "Frontend root HTTP 200" "$R" "200"

# 2. Health endpoint
info "TEST 2: API health /health"
R=$(curl -s --max-time 15 "$ALB/health")
check "Health returns ok" "$R" "ok"

# 3. Chat - English fleet question
info "TEST 3: /chat English fleet question"
R=$(curl -s --max-time 120 -X POST "$ALB/chat" \
  -H "Content-Type: application/json" \
  -d "{\"message\":\"Who are the top 3 riskiest drivers?\",\"session_id\":\"${SID_EN1}\",\"response_mode\":\"short\"}")
check "Chat returns result field" "$R" '"result"'
check "Chat not empty result" "$R" '[a-zA-Z0-9]'
echo "Response preview: $(echo $R | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('result','')[:200])" 2>/dev/null || echo $R | head -c 200)"

# 4. Chat - Hebrew question
info "TEST 4: /chat Hebrew question"
R=$(curl -s --max-time 120 -X POST "$ALB/chat" \
  -H "Content-Type: application/json" \
  -d "{\"message\":\"מי הנהג המסוכן ביותר?\",\"session_id\":\"${SID_HE1}\",\"response_mode\":\"short\"}")
check "Hebrew chat returns result" "$R" '"result"'
echo "Response preview: $(echo $R | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('result','')[:200])" 2>/dev/null || echo $R | head -c 200)"

# 5. Chat - fleet safety score
info "TEST 5: /chat fleet safety score"
R=$(curl -s --max-time 120 -X POST "$ALB/chat" \
  -H "Content-Type: application/json" \
  -d "{\"message\":\"Show me the fleet safety score\",\"session_id\":\"${SID_EN2}\",\"response_mode\":\"full\"}")
check "Fleet score returns result" "$R" '"result"'
check "Response has session_id" "$R" '"session_id"'
echo "Response preview: $(echo $R | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('result','')[:300])" 2>/dev/null || echo $R | head -c 300)"

# 6. CloudWatch logs - Frontend
info "TEST 6: CloudWatch /ecs/vcomm-poc-frontend logs"
LOG_COUNT=$(aws logs describe-log-streams \
  --log-group-name /ecs/vcomm-poc-frontend \
  --region $REGION \
  --query 'length(logStreams)' --output text 2>/dev/null || echo "0")
check "Frontend log streams exist" "$LOG_COUNT" "[1-9]"

# 7. CloudWatch logs - AgentCore Backend
info "TEST 7: CloudWatch /aws/agentcore/vcomm-poc-backend logs"
BACKEND_GROUPS=$(aws logs describe-log-groups \
  --log-group-name-prefix "/aws/vendedlogs/bedrock-agentcore" \
  --region $REGION \
  --query 'logGroups[*].logGroupName' --output text 2>/dev/null || echo "")
if [ -n "$BACKEND_GROUPS" ]; then
  green "AgentCore vended log groups found: $BACKEND_GROUPS"
  ((PASS++)) || true
else
  # Check our custom group
  CW=$(aws logs describe-log-groups \
    --log-group-name-prefix "/aws/agentcore" \
    --region $REGION \
    --query 'logGroups[*].logGroupName' --output text 2>/dev/null || echo "")
  check "AgentCore log group exists" "$CW" "agentcore"
fi

# 8. Recent frontend log events
info "TEST 8: Recent frontend log events after chat test"
RECENT=$(aws logs filter-log-events \
  --log-group-name /ecs/vcomm-poc-frontend \
  --region $REGION \
  --start-time $(( ($(date +%s) - 300) * 1000 )) \
  --filter-pattern "agentcore" \
  --query 'length(events)' --output text 2>/dev/null || echo "0")
check "Frontend logged AgentCore calls" "$RECENT" "[1-9]"

echo ""
echo "=================================================="
echo "Results: $PASS passed, $FAIL failed"
[ $FAIL -eq 0 ] && green "ALL TESTS PASSED" || red "SOME TESTS FAILED"
exit $FAIL
