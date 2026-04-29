"""Shared fixtures and constants for the vcomm e2e test suite.

Run:
    pytest tests/ -v
    pytest tests/ -v -k health
    pytest tests/test_cloudwatch.py -v -s   # -s streams CW poll output
"""

from __future__ import annotations

import os
import time
import uuid

import boto3
import pytest
import requests
from botocore.config import Config

# ---------------------------------------------------------------------------
# Constants — override any with env vars
# ---------------------------------------------------------------------------

# After HTTPS migration, primary URL is vcommapp.com
ALB_URL = os.getenv(
    "VCOMM_ALB_URL",
    "https://vcommapp.com",
)
REGION = os.getenv("AWS_DEFAULT_REGION", "us-east-1")
PROFILE = os.getenv("AWS_PROFILE", "vcomm-dev")

RUNTIME_ARN = os.getenv(
    "VCOMM_RUNTIME_ARN",
    "arn:aws:bedrock-agentcore:us-east-1:610019588209:runtime/VcommPocBackendRuntime-9c49ytHyZ5",
)

# CloudWatch log groups
BACKEND_LOG_PREFIX = "/aws/bedrock-agentcore/runtimes"
BACKEND_LOG_GROUP = (
    "/aws/bedrock-agentcore/runtimes/VcommPocBackendRuntime-9c49ytHyZ5-DEFAULT"
)
FRONTEND_LOG_GROUP = "/ecs/vcomm-poc-frontend"

# Timeouts
CHAT_TIMEOUT_S = 180       # ALB /chat (fleet Athena queries take 18-34 s)
RUNTIME_TIMEOUT_S = 600    # direct runtime invoke
CW_POLL_INTERVAL_S = 10    # seconds between CloudWatch polls
CW_MAX_WAIT_S = 120        # max seconds to wait for logs to propagate

# AgentCore runtimeSessionId must be >= 33 chars
MIN_SID_LEN = 33


def make_sid(prefix: str = "e2e") -> str:
    sid = f"{prefix}-{int(time.time())}-{uuid.uuid4().hex}"
    assert len(sid) >= MIN_SID_LEN
    return sid


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def aws_session():
    try:
        return boto3.Session(profile_name=PROFILE, region_name=REGION)
    except Exception:
        return boto3.Session(region_name=REGION)


@pytest.fixture(scope="session")
def logs_client(aws_session):
    return aws_session.client("logs", region_name=REGION)


@pytest.fixture(scope="session")
def agentcore_client(aws_session):
    return aws_session.client(
        "bedrock-agentcore",
        region_name=REGION,
        config=Config(read_timeout=RUNTIME_TIMEOUT_S, retries={"max_attempts": 0}),
    )


@pytest.fixture(scope="session")
def http_session():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def resolve_backend_log_group(logs_client) -> str:
    """Discover the active APPLICATION_LOGS group (suffix changes on recreate)."""
    resp = logs_client.describe_log_groups(logGroupNamePrefix=BACKEND_LOG_PREFIX)
    groups = [
        g["logGroupName"] for g in resp.get("logGroups", [])
        if "VcommPocBackendRuntime" in g["logGroupName"]
        and "APPLICATION_LOGS" in g["logGroupName"]
    ]
    return groups[0] if groups else BACKEND_LOG_GROUP


def poll_cw(logs_client, log_group: str, pattern: str,
            start_ms: int, timeout_s: int = CW_MAX_WAIT_S) -> list[str]:
    """Poll CloudWatch until pattern appears or timeout. Returns matching messages."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            resp = logs_client.filter_log_events(
                logGroupName=log_group,
                startTime=start_ms,
                filterPattern=pattern,
                limit=50,
            )
            events = resp.get("events", [])
            if events:
                return [e["message"] for e in events]
        except Exception:
            pass
        time.sleep(CW_POLL_INTERVAL_S)
    return []
