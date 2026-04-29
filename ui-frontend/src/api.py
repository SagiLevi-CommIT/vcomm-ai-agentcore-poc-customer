"""VCOMM Fleet Safety Analytics - FastAPI HTTP API.

Provides a ``POST /chat`` endpoint for programmatic access to the AgentCore
Runtime, mirroring the Streamlit UI's invocation pattern.
"""

import json
import logging
import os
import uuid

import boto3
from botocore.config import Config
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from rtl_markdown import sanitize_rich_html


def _sanitize_assistant_html(text: str) -> str:
    """Strip unsafe HTML from the assistant result (rich allowlist: lists, headings, etc.)."""
    if not text or not isinstance(text, str):
        return text
    return sanitize_rich_html(text)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

AGENTCORE_RUNTIME_ARN = os.getenv(
    "AGENTCORE_RUNTIME_ARN",
    "arn:aws:bedrock-agentcore:us-east-1:610019588209:runtime/VcommPocBackendRuntime-9c49ytHyZ5",
)
AWS_REGION = os.getenv("AWS_DEFAULT_REGION", "us-east-1")
DEFAULT_TENANT = os.getenv("DEFAULT_TENANT_ID", "default")

app = FastAPI(
    title="VCOMM Fleet Safety Analytics API",
    version="0.1.0",
    description="Programmatic access to the VCOMM Fleet Safety AgentCore backend.",
)

_agentcore_client = None


def _get_client():
    global _agentcore_client  # noqa: PLW0603
    if _agentcore_client is None:
        _agentcore_client = boto3.client(
            "bedrock-agentcore",
            region_name=AWS_REGION,
            config=Config(read_timeout=600),
        )
    return _agentcore_client


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    message: str
    session_id: str | None = None
    tenant_id: str | None = None
    response_mode: str = "full"


class ChatResponse(BaseModel):
    result: str
    session_id: str
    tool_trace: list = []
    cost: dict | None = None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/chat", response_model=ChatResponse)
async def chat(
    body: ChatRequest,
    request: Request,
    x_tenant_id: str | None = Header(None),
):
    """Send a message to the AgentCore Runtime and return the response."""
    tenant_id = x_tenant_id or body.tenant_id or DEFAULT_TENANT
    raw_session = body.session_id or ""
    session_id = raw_session if len(raw_session) >= 33 else f"session-{uuid.uuid4().hex}"

    logger.info(
        "POST /chat  tenant=%s  session=%s  message=%s",
        tenant_id,
        session_id,
        body.message[:80],
    )

    if not AGENTCORE_RUNTIME_ARN:
        raise HTTPException(
            status_code=500,
            detail="AGENTCORE_RUNTIME_ARN is not configured on the server.",
        )

    payload = {
        "prompt": body.message,
        "tenant_id": tenant_id,
        "session_id": session_id,
        "response_mode": body.response_mode,
    }

    try:
        client = _get_client()
        response = client.invoke_agent_runtime(
            agentRuntimeArn=AGENTCORE_RUNTIME_ARN,
            runtimeSessionId=session_id,
            payload=json.dumps(payload).encode("utf-8"),
            contentType="application/json",
            accept="application/json",
        )

        raw = response["response"].read()
        logger.info("AgentCore raw response (first 300 chars): %s", raw[:300])
        response_body = json.loads(raw)

        returned_session = response_body.get("session_id", session_id)

        sanitized_result = _sanitize_assistant_html(response_body.get("result", ""))

        return ChatResponse(
            result=sanitized_result,
            session_id=returned_session,
            tool_trace=response_body.get("tool_trace", []),
            cost=response_body.get("cost"),
        )

    except Exception:
        logger.exception("AgentCore invocation failed")
        raise HTTPException(
            status_code=502,
            detail="AgentCore invocation failed. See server logs for details.",
        )


@app.exception_handler(Exception)
async def _unhandled_exception(request: Request, exc: Exception):
    logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
    )
