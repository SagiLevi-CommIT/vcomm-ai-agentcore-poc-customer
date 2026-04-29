"""VCOMM Fleet Safety Analytics - Streamlit UI.

Calls AgentCore Runtime via boto3 for multi-turn fleet safety conversations.
"""

import json
import logging
import os
import re
import uuid

import boto3
import streamlit as st
from botocore.config import Config

from rtl_markdown import hebrew_bubble_inner_html, sanitize_rich_html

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

_DOLLAR_RE = re.compile(r"(?<!\$)\$(?!\$)")
_HEBREW_CHAR_RE = re.compile(r"[\u0590-\u05FF]")
_NON_SPACE_RE = re.compile(r"\S")

# Minimum share of Hebrew characters (vs total non-space letters) to consider
# a query or response Hebrew-majority. Covers mixed-language content with an
# explicit fallback to English/LTR below the threshold.
_HEBREW_MAJORITY_THRESHOLD = 0.30

QUICK_START_QUESTIONS = [
    "Who are my riskiest drivers?",
    "Show fleet safety score",
    "What are the top speeding violations this month?",
    "Give me a summary of harsh braking events",
    "Which vehicles need maintenance attention?",
]

QUICK_START_QUESTIONS_HE = [
    "מי הנהגים המסוכנים ביותר?",
    "הצג את ציון הבטיחות של הצי",
    "מהן עבירות המהירות המובילות החודש?",
    "סכם את אירועי הבלימה החזקה",
    "אילו רכבים זקוקים לטיפול תחזוקה?",
]

def _hebrew_ratio(text: str) -> float:
    if not text:
        return 0.0
    non_space = _NON_SPACE_RE.findall(text)
    if not non_space:
        return 0.0
    hebrew = _HEBREW_CHAR_RE.findall(text)
    return len(hebrew) / len(non_space)


def _is_hebrew_majority(text: str) -> bool:
    return _hebrew_ratio(text) >= _HEBREW_MAJORITY_THRESHOLD


def _escape_dollars(text: str) -> str:
    """Escape bare $ signs so Streamlit does not interpret them as LaTeX."""
    return _DOLLAR_RE.sub(r"\$", text)


def _rtl_response_wrapper(inner_html: str) -> str:
    """Wrap sanitized HTML for RTL display (scoped bubble — see ``.rtl-response`` in CSS)."""
    return f'<div dir="rtl" class="rtl-response">{inner_html}</div>'


def _render_assistant_body(text: str) -> None:
    """Render the assistant's result body with RTL + sanitization if needed."""
    if not text:
        return
    if text.startswith("<div dir=\"rtl\"") or _is_hebrew_majority(text):
        st.markdown(
            _rtl_response_wrapper(hebrew_bubble_inner_html(text)),
            unsafe_allow_html=True,
        )
    else:
        st.markdown(_escape_dollars(text))


def _get_agentcore_client():
    """Return a cached boto3 AgentCore client with a generous read timeout."""
    return boto3.client(
        "bedrock-agentcore",
        region_name=AWS_REGION,
        config=Config(read_timeout=600),
    )


def _new_session_id() -> str:
    return f"session-{uuid.uuid4().hex}"


# ---------------------------------------------------------------------------
# Page configuration
# ---------------------------------------------------------------------------

def configure_page():
    st.set_page_config(
        page_title="VCOMM Fleet Safety Analytics",
        page_icon="\U0001F6E1",  # shield
        layout="wide",
    )

    st.markdown(
        """
        <style>
        h1, h2, h3 { color: #0f2b46; }
        a { color: #0f2b46; }
        a:hover { color: #1a3d5c; }
        .stCodeBlock { border-left: 3px solid #0f2b46; }
        .streamlit-expanderHeader { background-color: rgba(15, 43, 70, 0.08); }
        /* RTL: assistant / Hebrew user bubbles only (not whole page) */
        .rtl-response {
            direction: rtl;
            text-align: right;
            unicode-bidi: plaintext;
        }
        .rtl-response * {
            direction: rtl;
        }
        .rtl-response ul,
        .rtl-response ol {
            direction: rtl;
            text-align: right;
            padding-right: 1.5rem;
            padding-left: 0;
            list-style-position: inside;
        }
        .rtl-response li {
            direction: rtl;
            text-align: right;
            unicode-bidi: plaintext;
        }
        .rtl-response p {
            direction: rtl;
        }
        .rtl-response strong,
        .rtl-response span {
            unicode-bidi: plaintext;
        }
        .rtl-response pre,
        .rtl-response code {
            direction: ltr;
            text-align: left;
            unicode-bidi: isolate;
        }
        .rtl-response a {
            unicode-bidi: plaintext;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------

def init_session_state():
    if "messages" not in st.session_state:
        st.session_state.messages = []
    if "session_id" not in st.session_state:
        st.session_state.session_id = _new_session_id()
    if "response_mode" not in st.session_state:
        st.session_state.response_mode = "full"


# ---------------------------------------------------------------------------
# Sidebar
# ---------------------------------------------------------------------------

def render_sidebar():
    with st.sidebar:
        st.header("Session Info")
        st.text(f"Session: {st.session_state.session_id[:20]}...")
        st.text(f"Messages: {len(st.session_state.messages)}")

        if st.button("New Conversation"):
            st.session_state.messages = []
            st.session_state.session_id = _new_session_id()
            st.rerun()

        st.divider()
        st.session_state.response_mode = st.radio(
            "Response mode",
            ["full", "short"],
            index=0,
            help="Short = one-sentence answer. Full = detailed multi-section response.",
        )

        st.divider()
        st.caption("VCOMM Fleet Safety Analytics")
        st.caption(f"Region: {AWS_REGION}")
        if AGENTCORE_RUNTIME_ARN:
            short_arn = AGENTCORE_RUNTIME_ARN.split("/")[-1]
            st.caption(f"Runtime: {short_arn}")


# ---------------------------------------------------------------------------
# AgentCore invocation
# ---------------------------------------------------------------------------

def call_agentcore(query: str) -> dict:
    """Invoke AgentCore Runtime and return the parsed response body."""
    if not AGENTCORE_RUNTIME_ARN:
        logger.error("AGENTCORE_RUNTIME_ARN is not configured")
        return {
            "error": (
                "AgentCore Runtime ARN not configured. "
                "Set the AGENTCORE_RUNTIME_ARN environment variable."
            )
        }

    try:
        client = _get_agentcore_client()
        payload = {
            "prompt": query,
            "tenant_id": DEFAULT_TENANT,
            "session_id": st.session_state.session_id,
            "response_mode": st.session_state.get("response_mode", "full"),
        }

        logger.info(
            "Invoking AgentCore Runtime: %s  session=%s",
            AGENTCORE_RUNTIME_ARN,
            st.session_state.session_id,
        )

        response = client.invoke_agent_runtime(
            agentRuntimeArn=AGENTCORE_RUNTIME_ARN,
            runtimeSessionId=st.session_state.session_id,
            payload=json.dumps(payload).encode("utf-8"),
            contentType="application/json",
            accept="application/json",
        )

        raw = response["response"].read()
        logger.info("Raw response (first 300 chars): %s", raw[:300])
        response_body = json.loads(raw)

        if "session_id" in response_body:
            st.session_state.session_id = response_body["session_id"]

        return response_body

    except Exception:
        logger.exception("AgentCore invocation failed")
        return {"error": "AgentCore invocation failed. Check logs for details."}


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------

def render_tool_trace(tool_trace: list):
    """Show tool usage details inside an expander."""
    if not tool_trace:
        return
    label = f"Analysis tools used ({len(tool_trace)})"
    with st.expander(label, expanded=False):
        for i, step in enumerate(tool_trace, 1):
            if isinstance(step, dict):
                tool_name = step.get("tool", step.get("name", f"Step {i}"))
                st.markdown(f"**{i}. {tool_name}**")
                if "input" in step:
                    st.json(step["input"])
                if "output" in step:
                    st.markdown(_escape_dollars(str(step["output"])))
            else:
                st.markdown(f"**{i}.** {_escape_dollars(str(step))}")


def render_cost(cost: dict | None):
    """Display estimated cost if the response includes it."""
    if not cost:
        return
    total = cost.get("total")
    if total is not None:
        st.caption(f"Estimated cost: \\${total:.4f}")


def render_assistant_response(response: dict):
    """Render the full assistant response block."""
    if "error" in response:
        st.error(response["error"])
        return response["error"]

    result = response.get("result", "No response received.")
    _render_assistant_body(result)

    render_tool_trace(response.get("tool_trace", []))
    render_cost(response.get("cost"))

    return result


# ---------------------------------------------------------------------------
# Chat history
# ---------------------------------------------------------------------------

def render_message_history():
    for msg in st.session_state.messages:
        with st.chat_message(msg["role"]):
            if msg["role"] == "assistant":
                _render_assistant_body(msg["content"])
            else:
                if _is_hebrew_majority(msg["content"]):
                    st.markdown(
                        _rtl_response_wrapper(hebrew_bubble_inner_html(msg["content"])),
                        unsafe_allow_html=True,
                    )
                else:
                    st.markdown(_escape_dollars(msg["content"]))
            if msg["role"] == "assistant" and msg.get("tool_trace"):
                render_tool_trace(msg["tool_trace"])


# ---------------------------------------------------------------------------
# Quick-start questions
# ---------------------------------------------------------------------------

def render_quick_start() -> str | None:
    """Show example question buttons when conversation is empty.

    English and Hebrew sets are shown side by side so the user can pick the
    language directly; clicking either forwards the text verbatim.
    """
    if st.session_state.messages:
        return None

    st.markdown("#### Quick start - try one of these questions:")
    cols = st.columns(len(QUICK_START_QUESTIONS))
    for col, q in zip(cols, QUICK_START_QUESTIONS):
        if col.button(q, use_container_width=True, key=f"qs_en_{q}"):
            return q

    st.markdown(
        _rtl_response_wrapper(
            sanitize_rich_html("<h4>התחלה מהירה - נסו אחת מהשאלות האלה:</h4>")
        ),
        unsafe_allow_html=True,
    )
    he_cols = st.columns(len(QUICK_START_QUESTIONS_HE))
    for col, q in zip(he_cols, QUICK_START_QUESTIONS_HE):
        if col.button(q, use_container_width=True, key=f"qs_he_{q}"):
            return q
    return None


# ---------------------------------------------------------------------------
# Process a user query
# ---------------------------------------------------------------------------

def process_query(prompt: str):
    st.session_state.messages.append({"role": "user", "content": prompt})

    with st.chat_message("user"):
        if _is_hebrew_majority(prompt):
            st.markdown(
                _rtl_response_wrapper(hebrew_bubble_inner_html(prompt)),
                unsafe_allow_html=True,
            )
        else:
            st.markdown(_escape_dollars(prompt))

    with st.chat_message("assistant"):
        spinner_msg = "מנתח נתוני צי..." if _is_hebrew_majority(prompt) else "Analyzing fleet data..."
        with st.spinner(spinner_msg):
            response = call_agentcore(prompt)
        result_text = render_assistant_response(response)

    st.session_state.messages.append(
        {
            "role": "assistant",
            "content": result_text,
            "tool_trace": response.get("tool_trace", []),
        }
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    configure_page()
    init_session_state()
    render_sidebar()

    st.markdown(
        "<h1 style='text-align:center;'>VCOMM Fleet Safety Analytics</h1>",
        unsafe_allow_html=True,
    )
    st.markdown(
        "<p style='text-align:center; color:#5a6f80;'>"
        "Ask questions about driver behavior, fleet safety scores, and vehicle analytics."
        "</p>",
        unsafe_allow_html=True,
    )

    quick_q = render_quick_start()
    render_message_history()

    user_input = st.chat_input("Ask about fleet safety, driver risk, or vehicle data...")

    prompt = quick_q or user_input
    if prompt:
        process_query(prompt)


if __name__ == "__main__":
    main()
