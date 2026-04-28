# AgentCore Invocation - Correct API Usage

## ✅ Correct boto3 Method

The correct method to invoke AWS Bedrock AgentCore Runtime is:

```python
import boto3
import json

# Initialize client
agentcore_client = boto3.client('bedrock-agentcore', region_name='us-east-1')

# Invoke AgentCore Runtime
response = agentcore_client.invoke_agent_runtime(
    runtimeArn='arn:aws:bedrock-agentcore:us-east-1:050348099257:runtime/vcommpocbackend-W4A0wz85V2',
    inputText='Your query here',
    sessionId='unique-session-id'
)

# Parse response
response_body = json.loads(response['body'].read())
result = response_body.get('result', '')
```

## 🚫 Common Mistakes

### ❌ Wrong Service Name
```python
# WRONG - This service doesn't exist
client = boto3.client('bedrock-agentcore-runtime')
```

### ✅ Correct Service Name
```python
# CORRECT
client = boto3.client('bedrock-agentcore')
```

### ❌ Wrong Method Name
```python
# WRONG - This method doesn't exist
response = client.invoke_runtime(...)
```

### ✅ Correct Method Name
```python
# CORRECT
response = client.invoke_agent_runtime(...)
```

### ❌ Wrong Parameters
```python
# WRONG - These parameters don't work
response = client.invoke_agent_runtime(
    runtimeArn=arn,
    body=json.dumps(payload),
    contentType='application/json'
)
```

### ✅ Correct Parameters
```python
# CORRECT
response = client.invoke_agent_runtime(
    runtimeArn=arn,
    inputText=query_text,
    sessionId=session_id
)
```

## 📝 Full Working Example

```python
import json
import boto3
from datetime import datetime

# Configuration
AGENTCORE_RUNTIME_ARN = "arn:aws:bedrock-agentcore:us-east-1:050348099257:runtime/vcommpocbackend-W4A0wz85V2"
AWS_REGION = "us-east-1"

# Initialize client
agentcore_client = boto3.client('bedrock-agentcore', region_name=AWS_REGION)

def invoke_agentcore(query: str) -> dict:
    """Invoke AgentCore Runtime with a query"""
    try:
        # Generate unique session ID
        session_id = f"session-{hash(query) % 10000}"
        
        print(f"🚀 Invoking AgentCore with query: {query[:50]}...")
        
        # Invoke AgentCore
        response = agentcore_client.invoke_agent_runtime(
            runtimeArn=AGENTCORE_RUNTIME_ARN,
            inputText=query,
            sessionId=session_id
        )
        
        # Parse response
        response_body = json.loads(response['body'].read())
        
        print(f"✅ Response received: {response_body.get('result', '')[:100]}...")
        
        return response_body
        
    except agentcore_client.exceptions.ThrottlingException:
        print("⚠️ AgentCore is throttling requests")
        return {"error": "Throttling - please try again"}
        
    except agentcore_client.exceptions.ValidationException as e:
        print(f"❌ Validation error: {e}")
        return {"error": f"Invalid request: {str(e)}"}
        
    except Exception as e:
        print(f"❌ Error: {e}")
        return {"error": str(e)}

# Test invocation
if __name__ == "__main__":
    result = invoke_agentcore("What is the status of my data?")
    print(json.dumps(result, indent=2))
```

## 🔍 Available Methods

To see all available methods for bedrock-agentcore client:

```python
import boto3
client = boto3.client('bedrock-agentcore', region_name='us-east-1')
print([method for method in dir(client) if not method.startswith('_')])
```

**Key methods:**
- `invoke_agent_runtime` - Invoke the AgentCore runtime
- `invoke_code_interpreter` - Invoke code interpreter
- `stop_runtime_session` - Stop a runtime session

## 📚 Response Structure

Expected response format:

```json
{
  "result": "The response from Claude Sonnet 4 model",
  "metadata": {
    "agent_id": "...",
    "session_id": "...",
    "completion_reason": "..."
  }
}
```

## 🧪 Testing

Test from CLI:

```bash
aws bedrock-agentcore invoke-agent-runtime \
  --runtime-arn arn:aws:bedrock-agentcore:us-east-1:050348099257:runtime/vcommpocbackend-W4A0wz85V2 \
  --input-text "Test query" \
  --session-id "test-session-123" \
  --region us-east-1
```

## ⚙️ Environment Setup

Required IAM permissions:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "bedrock-agentcore:InvokeAgentRuntime"
      ],
      "Resource": "arn:aws:bedrock-agentcore:us-east-1:050348099257:runtime/*"
    }
  ]
}
```

## 🔗 References

- Runtime ARN: `arn:aws:bedrock-agentcore:us-east-1:050348099257:runtime/vcommpocbackend-W4A0wz85V2`
- Service Name: `bedrock-agentcore`
- Region: `us-east-1`
- Model: `anthropic.claude-sonnet-4-20250514-v1:0`
