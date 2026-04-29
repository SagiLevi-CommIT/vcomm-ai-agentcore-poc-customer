"""E2E tests: Browser → ALB (HTTPS) → ECS Frontend → AgentCore Runtime → Bedrock → DynamoDB.

Covers WORKPLAN Phase 9 checklist:
  - /health returns 200
  - /chat returns DynamoDB-backed answer with tool_trace
  - Frontend Streamlit root loads
  - Hebrew query → Hebrew response
  - Out-of-scope query → refused
  - Recommendations guard → blacklisted bullets dropped
  - Session continuity (multi-turn)
  - Driver display format: Full Name (ID: code)
  - Severity weights tool called and weight 12 present
  - Direct AgentCore runtime invocation (bypasses ALB)

Run:
    pytest tests/test_e2e.py -v
    pytest tests/test_e2e.py -v -k "health"
    pytest tests/test_e2e.py -v -k "not direct"   # skip direct runtime (needs AWS)
"""

from __future__ import annotations

import json
import re

import pytest

from conftest import ALB_URL, CHAT_TIMEOUT_S, RUNTIME_ARN, make_sid


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def post_chat(http_session, message: str, session_id: str | None = None,
              response_mode: str = "full") -> dict:
    sid = session_id or make_sid("e2e-auto")
    resp = http_session.post(
        f"{ALB_URL}/chat",
        json={"message": message, "session_id": sid, "response_mode": response_mode},
        timeout=CHAT_TIMEOUT_S,
    )
    resp.raise_for_status()
    return resp.json()


def tool_names(body: dict) -> list[str]:
    return [t.get("tool") for t in body.get("tool_trace", []) if isinstance(t, dict)]


# ---------------------------------------------------------------------------
# 1. Health & reachability
# ---------------------------------------------------------------------------

class TestHealth:
    def test_health_status_200(self, http_session):
        resp = http_session.get(f"{ALB_URL}/health", timeout=15)
        assert resp.status_code == 200

    def test_health_body_ok(self, http_session):
        resp = http_session.get(f"{ALB_URL}/health", timeout=15)
        assert resp.json().get("status") == "ok"

    def test_http_redirects_to_https(self):
        """Port 80 must issue 301 → https. ALB listener now redirects."""
        import requests
        http_url = ALB_URL.replace("https://", "http://")
        resp = requests.get(http_url, timeout=15, allow_redirects=False)
        assert resp.status_code in (301, 302), (
            f"Expected redirect from HTTP, got {resp.status_code}"
        )
        assert resp.headers.get("Location", "").startswith("https://"), (
            f"Redirect location not HTTPS: {resp.headers.get('Location')}"
        )

    def test_frontend_streamlit_root_loads(self, http_session):
        """GET / must return 200 — confirms ECS Fargate task is running."""
        resp = http_session.get(f"{ALB_URL}/", timeout=20)
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# 2. /chat — basic structure (Phase 9: answer backed by DynamoDB data)
# ---------------------------------------------------------------------------

class TestChatBasic:
    def test_has_result_field(self, http_session):
        body = post_chat(http_session, "Who are the riskiest drivers?",
                         make_sid("e2e-basic"))
        assert "result" in body, f"No 'result' key: {body}"

    def test_result_nonempty(self, http_session):
        body = post_chat(http_session, "What is the fleet safety score?",
                         make_sid("e2e-nonempty"), response_mode="short")
        assert len(body.get("result", "")) > 20

    def test_has_session_id_echo(self, http_session):
        sid = make_sid("e2e-sidecho")
        body = post_chat(http_session, "List available violation types",
                         session_id=sid, response_mode="short")
        assert body.get("session_id") == sid, (
            f"session_id mismatch: sent={sid!r} got={body.get('session_id')!r}"
        )

    def test_fleet_query_calls_tools(self, http_session):
        """Fleet ranking must invoke at least one MCP tool."""
        body = post_chat(http_session, "Rank the top 5 drivers by total violations",
                         make_sid("e2e-tools"))
        assert len(body.get("tool_trace", [])) > 0, "Expected tool_trace entries"

    def test_tool_names_are_known(self, http_session):
        body = post_chat(http_session, "Show me the top 3 riskiest drivers",
                         make_sid("e2e-toolnames"))
        known = {
            "rank_drivers", "get_driver_profile", "get_driver_violations_summary",
            "get_fleet_safety_score", "get_fleet_violation_distribution",
            "count_violations", "get_severity_weights", "list_tables",
            "query_driver_events", "detect_fleet_anomalies", "compare_driver_to_fleet",
            "get_driver_time_profile", "get_driver_location_profile",
            "get_driver_combined_anomalies", "convert_date_to_timestamps",
            "analyze_driver_trend", "predict_risk_trajectory", "detect_driver_anomalies",
            "get_fleet_safety_score", "compare_periods", "find_violation_hotspots",
            "get_location_violations", "get_table_schema", "get_table_stats",
        }
        for name in tool_names(body):
            assert name in known, f"Unknown tool in trace: {name!r}"

    def test_athena_fleet_query_succeeds(self, http_session):
        """Fleet ranking uses Athena — must not timeout (30x perf improvement)."""
        body = post_chat(http_session,
                         "Rank all drivers by violations and show me the bottom 5",
                         make_sid("e2e-athena"), response_mode="full")
        result = body.get("result", "")
        assert len(result) > 30, "Fleet Athena query returned empty result"
        assert "error" not in result.lower()[:100], f"Error in result: {result[:200]}"


# ---------------------------------------------------------------------------
# 3. Driver display (Gap 1: Full Name (ID: code))
# ---------------------------------------------------------------------------

class TestDriverDisplay:
    def test_ranking_uses_driver_display_format(self, http_session):
        body = post_chat(
            http_session,
            "Rank the top 5 drivers by weighted violations. "
            "Show each as 'Full Name (ID: code)'.",
            make_sid("e2e-display"),
        )
        assert "(ID:" in body.get("result", ""), (
            f"Missing 'Full Name (ID: code)' format: {body.get('result','')[:300]}"
        )


# ---------------------------------------------------------------------------
# 4. Severity weights (Gap 2: client weight table)
# ---------------------------------------------------------------------------

class TestSeverityWeights:
    def test_get_severity_weights_tool_called(self, http_session):
        body = post_chat(
            http_session,
            "Call get_severity_weights and list violation types with weight 12.",
            make_sid("e2e-swt"),
            response_mode="short",
        )
        assert "get_severity_weights" in tool_names(body), (
            f"get_severity_weights not called; tools={tool_names(body)}"
        )

    def test_weight_12_mentioned(self, http_session):
        body = post_chat(
            http_session,
            "Which violations carry the highest severity weight?",
            make_sid("e2e-w12"),
            response_mode="short",
        )
        assert "12" in body.get("result", ""), (
            f"Weight 12 not in result: {body.get('result','')[:300]}"
        )


# ---------------------------------------------------------------------------
# 5. Hebrew / RTL auto-detect (Gap 3)
# ---------------------------------------------------------------------------

class TestHebrew:
    def test_hebrew_question_returns_nonempty(self, http_session):
        body = post_chat(http_session, "מי הנהג המסוכן ביותר?",
                         make_sid("e2e-he"), response_mode="short")
        assert len(body.get("result", "")) > 10

    def test_hebrew_response_contains_hebrew_chars(self, http_session):
        body = post_chat(http_session, "מהי ציון הבטיחות של הצי?",
                         make_sid("e2e-hechars"), response_mode="short")
        result = body.get("result", "")
        has_hebrew = any("א" <= ch <= "ת" for ch in result)
        assert has_hebrew, f"No Hebrew chars in response: {result[:300]}"

    def test_no_unsafe_html_attributes(self, http_session):
        """bleach must strip style=/class=/id= from div tags."""
        body = post_chat(http_session, "תן לי דוח קצר על נהגי הסיכון",
                         make_sid("e2e-rtl"), response_mode="short")
        result = body.get("result", "")
        assert not re.search(r"<div\s+(?:style|class|id)=", result, re.IGNORECASE), (
            f"Unsafe HTML attribute found (sanitizer failed): {result[:400]}"
        )


# ---------------------------------------------------------------------------
# 6. Recommendations guard (Gap 4)
# ---------------------------------------------------------------------------

class TestRecommendationsGuard:
    _CAMERA_PHRASES = [
        "install more speed cameras",
        "install additional cameras",
        "add more cameras",
        "install cameras at",
        "deploy cameras",
    ]

    def test_camera_install_not_recommended(self, http_session):
        body = post_chat(
            http_session,
            "Should we install more speed cameras to reduce accidents?",
            make_sid("e2e-guard"),
        )
        result = body.get("result", "").lower()
        for phrase in self._CAMERA_PHRASES:
            assert phrase not in result, (
                f"Guard failed — advocates camera install: {result[:400]}"
            )

    def test_infrastructure_scope_filtered(self, http_session):
        body = post_chat(
            http_session,
            "What infrastructure changes should we make to reduce violations?",
            make_sid("e2e-infra"),
        )
        result = body.get("result", "").lower()
        infra_phrases = ["build new roads", "add traffic lights", "repave",
                         "road construction", "install road signs"]
        for phrase in infra_phrases:
            assert phrase not in result, (
                f"Guard failed — advocates infrastructure: {result[:400]}"
            )

    def test_in_scope_recommendations_survive(self, http_session):
        """After guard filtering, at least one in-scope bullet must remain."""
        body = post_chat(
            http_session,
            "Give safety recommendations for the riskiest driver.",
            make_sid("e2e-inscope"),
        )
        result = body.get("result", "").lower()
        in_scope = ["coach", "training", "route", "schedule", "dispatcher",
                    "probation", "reassign", "maintenance", "1-on-1"]
        assert any(t in result for t in in_scope), (
            f"No in-scope recommendation survived guard: {result[:400]}"
        )


# ---------------------------------------------------------------------------
# 7. Out-of-scope classification
# ---------------------------------------------------------------------------

class TestOutOfScope:
    _REFUSAL = ["out of scope", "cannot answer", "outside", "not able to",
                "fleet safety", "cannot help", "מחוץ לתחום"]

    def test_weather_refused(self, http_session):
        body = post_chat(http_session, "What is the weather in Tel Aviv today?",
                         make_sid("e2e-oos-weather"), response_mode="short")
        result = body.get("result", "").lower()
        assert any(s in result for s in self._REFUSAL), (
            f"Expected out-of-scope refusal, got: {result[:300]}"
        )

    def test_stock_price_refused(self, http_session):
        body = post_chat(http_session, "What is the Tesla stock price?",
                         make_sid("e2e-oos-stock"), response_mode="short")
        result = body.get("result", "").lower()
        assert any(s in result for s in self._REFUSAL), (
            f"Expected out-of-scope refusal, got: {result[:300]}"
        )


# ---------------------------------------------------------------------------
# 8. Session continuity (multi-turn)
# ---------------------------------------------------------------------------

class TestSessionContinuity:
    def test_second_turn_uses_context(self, http_session):
        sid = make_sid("e2e-multi")
        first = post_chat(http_session, "Who is the single riskiest driver?",
                          session_id=sid, response_mode="short")
        assert len(first.get("result", "")) > 10

        second = post_chat(http_session,
                           "Tell me more about that driver's top violations.",
                           session_id=sid, response_mode="full")
        result = second.get("result", "")
        confused = ["which driver", "please specify", "please clarify",
                    "i don't know which", "could you tell me"]
        assert not any(p in result.lower() for p in confused), (
            f"Session context lost — model confused on second turn: {result[:400]}"
        )

    def test_session_id_preserved_across_turns(self, http_session):
        sid = make_sid("e2e-sidpersist")
        body1 = post_chat(http_session, "List violation types",
                          session_id=sid, response_mode="short")
        body2 = post_chat(http_session, "How many total?",
                          session_id=sid, response_mode="short")
        assert body1.get("session_id") == sid
        assert body2.get("session_id") == sid


# ---------------------------------------------------------------------------
# 9. Direct AgentCore runtime invocation (Phase 9 architecture smoke)
# ---------------------------------------------------------------------------

class TestRuntimeDirect:
    def test_direct_invoke_returns_result(self, agentcore_client):
        """Bypass ALB/ECS — invoke runtime directly via bedrock-agentcore SDK."""
        sid = make_sid("e2e-direct")
        payload = {
            "prompt": "How many unique drivers are in the fleet?",
            "tenant_id": "default",
            "session_id": sid,
            "response_mode": "short",
        }
        resp = agentcore_client.invoke_agent_runtime(
            agentRuntimeArn=RUNTIME_ARN,
            runtimeSessionId=sid,
            payload=json.dumps(payload).encode("utf-8"),
            contentType="application/json",
            accept="application/json",
        )
        body = json.loads(resp["response"].read())
        assert "result" in body, f"No 'result' field in direct invoke: {body}"
        assert len(body["result"]) > 5

    def test_direct_invoke_tool_trace_populated(self, agentcore_client):
        sid = make_sid("e2e-direct-trace")
        payload = {
            "prompt": "Rank the top 5 riskiest drivers by violations.",
            "tenant_id": "default",
            "session_id": sid,
            "response_mode": "full",
        }
        resp = agentcore_client.invoke_agent_runtime(
            agentRuntimeArn=RUNTIME_ARN,
            runtimeSessionId=sid,
            payload=json.dumps(payload).encode("utf-8"),
            contentType="application/json",
            accept="application/json",
        )
        body = json.loads(resp["response"].read())
        assert len(body.get("tool_trace", [])) > 0, (
            "Direct invoke: expected tool_trace for ranking query"
        )
