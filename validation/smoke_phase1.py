"""Local smoke tests for Phases 1-5 (no AWS required).

Covers:
- Driver-name enrichment (Gap 1): walker behavior across canned responses.
- Severity weights (Gap 2): weight lookup, aggregate enrichment, get_severity_weights shape.
- Recommendations guard (Gap 4): blacklist rewrite, in-scope preservation, mixed handling.
- Hebrew/RTL sanitizer (Gap 3): API _sanitize_assistant_html tag allowlist + XSS stripping.
- Silent insights (Gap 5): z-score stability on flat / spiky / low-confidence inputs,
  city labelling, analytics_rules playbook shape.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "agentcore-be" / "src"))

os.environ.setdefault("SECRET_APP_CONFIG", "vcomm/app-config")


def _load_playbook_section(file_name: str) -> dict:
    yaml_path = REPO / "agentcore-be" / "src" / "vcomm" / "playbook" / file_name
    with yaml_path.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _preload_caches(mcp_srv) -> tuple[dict, dict]:
    mcp_srv._driver_names_cache = None
    mcp_srv._weight_points_cache = None

    driver_section = _load_playbook_section("driver_names.yaml")
    drivers = {}
    for entry in driver_section.get("drivers", []):
        code = str(entry["code"]).strip()
        name = str(entry.get("name_he") or "").strip()
        drivers[code] = {
            "code": code, "name": name, "region": entry.get("region", ""),
            "display": f"{name} (ID: {code})" if name else f"Driver {code}",
        }
    mcp_srv._driver_names_cache = drivers

    bm_section = _load_playbook_section("driver_behavior_model.yaml")
    weights = {}
    for entry in bm_section.get("severity_weights", []):
        vt = str(entry["violation_type"]).strip()
        weights[vt] = {
            "violation_type": vt,
            "weight_points": int(entry.get("weight_points", 0)),
            "description_en": entry.get("description_en", ""),
            "description_he": entry.get("description_he", ""),
            "data_available": bool(entry.get("data_available", False)),
            "sub_types": entry.get("sub_types", []),
        }
    mcp_srv._weight_points_cache = weights

    import types
    analytics_section = _load_playbook_section("analytics_rules.yaml")
    stub_config = types.SimpleNamespace(
        playbook={
            "driver_behavior_model": bm_section,
            "driver_names": driver_section,
            "analytics_rules": analytics_section,
        },
    )
    sys.modules["vcomm.config"] = types.SimpleNamespace(config=stub_config)

    return drivers, weights


def main() -> int:
    from vcomm.mcp_server import server as mcp_srv  # noqa: WPS433

    built, weights = _preload_caches(mcp_srv)

    checks: list[tuple[str, bool, str]] = []

    mapped_code = next(iter(built.keys()))
    expected_display = built[mapped_code]["display"]

    response_a = {"driver_id": mapped_code, "total_violations": 42}
    mcp_srv._enrich_drivers_inplace(response_a)
    checks.append((
        "single driver_id enriched",
        response_a.get("driver_display") == expected_display,
        f"{response_a!r}",
    ))

    response_b = {
        "drivers": [
            {"driver_id": mapped_code, "total_violations": 10},
            {"driver_id": "9999999_missing", "total_violations": 5},
        ],
    }
    mcp_srv._enrich_drivers_inplace(response_b)
    checks.append((
        "list mapped driver enriched",
        response_b["drivers"][0].get("driver_display") == expected_display,
        f"{response_b!r}",
    ))
    checks.append((
        "list unmapped driver fallback",
        response_b["drivers"][1].get("driver_display") == "Driver 9999999_missing",
        f"{response_b!r}",
    ))

    response_c = {"per_driver_avg": {mapped_code: 87.5, "9999999_missing": 60.0}}
    mcp_srv._enrich_drivers_inplace(response_c)
    checks.append((
        "per_driver_avg parallel display map",
        response_c.get("per_driver_avg_display", {}).get(mapped_code) == expected_display,
        f"{response_c!r}",
    ))

    response_d = {"violations": [{"driver": mapped_code, "violation_type": "harsh_braking"}]}
    mcp_srv._enrich_drivers_inplace(response_d)
    checks.append((
        "driver (no _id suffix) enriched",
        response_d["violations"][0].get("driver_display") == expected_display,
        f"{response_d!r}",
    ))

    response_e = {"list_tables": [{"table_name": "foo", "count": 10}]}
    before = repr(response_e)
    mcp_srv._enrich_drivers_inplace(response_e)
    checks.append((
        "no enrichment when no driver fields",
        repr(response_e) == before,
        f"before={before} after={response_e!r}",
    ))

    hebrew_entry = next(
        (code for code, rec in built.items() if any(
            "\u0590" <= ch <= "\u05FF" for ch in rec["display"]
        )),
        None,
    )
    checks.append((
        "hebrew name preserved in mapping",
        hebrew_entry is not None,
        f"sample_code={hebrew_entry!r}",
    ))

    allowed_weights = {1, 2, 4, 6, 8, 12}
    weights_ok = all(w["weight_points"] in allowed_weights for w in weights.values())
    checks.append((
        "all weights in {1,2,4,6,8,12}",
        weights_ok,
        f"values={sorted({w['weight_points'] for w in weights.values()})}",
    ))

    from vcomm.guard.jargon import strip_analyst_jargon

    stripped = strip_analyst_jargon(
        "z_score baseline_stdev confidence_n percentile stdev"
    )
    j_ok = all(
        tok not in stripped.lower()
        for tok in ("z_score", "baseline_stdev", "confidence_n", "percentile", "stdev")
    )
    checks.append(("jargon strip removes analyst tokens", j_ok, stripped[:160]))

    checks.append((
        "fleet KPI tools are registered",
        all(
            hasattr(mcp_srv, fn)
            for fn in (
                "get_fleet_driving_summary",
                "get_fleet_weekday_profile",
                "get_fleet_problem_days",
            )
        ),
        "missing MCP tool",
    ))

    checks.append((
        "_weight_points returns 12 for red_light_violations",
        mcp_srv._weight_points("red_light_violations") == 12,
        f"got={mcp_srv._weight_points('red_light_violations')}",
    ))
    checks.append((
        "_weight_points returns 4 for harsh_braking_violations",
        mcp_srv._weight_points("harsh_braking_violations") == 4,
        f"got={mcp_srv._weight_points('harsh_braking_violations')}",
    ))
    checks.append((
        "_weight_points returns 0 for unknown",
        mcp_srv._weight_points("totally_made_up") == 0,
        f"got={mcp_srv._weight_points('totally_made_up')}",
    ))

    enriched = mcp_srv._attach_weights_to_by_type({
        "red_light_violations": 3,
        "harsh_braking_violations": 10,
        "stop_sign_violations": 1,
    })
    by_type = {e["violation_type"]: e for e in enriched}
    red_ok = (
        by_type["red_light_violations"]["weight_points"] == 12
        and by_type["red_light_violations"]["weighted_contribution"] == 36
    )
    braking_ok = (
        by_type["harsh_braking_violations"]["weight_points"] == 4
        and by_type["harsh_braking_violations"]["weighted_contribution"] == 40
    )
    stop_ok = (
        by_type["stop_sign_violations"]["weight_points"] == 8
        and by_type["stop_sign_violations"]["weighted_contribution"] == 8
    )
    checks.append((
        "_attach_weights_to_by_type multiplies count x weight",
        red_ok and braking_ok and stop_ok,
        f"enriched={enriched!r}",
    ))
    checks.append((
        "_attach_weights_to_by_type sorts by weighted_contribution desc",
        enriched[0]["weighted_contribution"] >= enriched[-1]["weighted_contribution"],
        f"order={[e['violation_type'] for e in enriched]}",
    ))

    import json as _json

    weight_table_json = mcp_srv.get_severity_weights()
    weight_table = _json.loads(weight_table_json)
    checks.append((
        "get_severity_weights returns non-empty table",
        weight_table["total_entries"] >= 13
        and "weight_table" in weight_table
        and "fleet_safety_score" in weight_table,
        f"keys={list(weight_table.keys())}",
    ))
    unique_values = set(weight_table["unique_weight_values"])
    checks.append((
        "get_severity_weights unique values subset of {1,2,4,6,8,12}",
        unique_values <= allowed_weights and len(unique_values) >= 4,
        f"values={sorted(unique_values)}",
    ))

    has_declared_only = any(
        not row.get("data_available") for row in weight_table["weight_table"]
    )
    checks.append((
        "declared-only client entries preserved",
        has_declared_only,
        f"entries_declared_only={weight_table['entries_declared_only']}",
    ))

    from vcomm.guard.recommendations import (  # noqa: WPS433
        REFUSAL_EN,
        REFUSAL_HE,
        sanitize_recommendations,
    )

    cam_text = "Recommendations:\n- Install more speed cameras at the junction.\n"
    sanitized, rewritten, _ = sanitize_recommendations(cam_text)
    checks.append((
        "guard: rewrites 'install more speed cameras'",
        rewritten and "Install more speed cameras" not in sanitized and REFUSAL_EN in sanitized,
        f"sanitized={sanitized!r}",
    ))

    coach_text = "Recommendations:\n- Coach driver X 1-on-1 on harsh braking.\n"
    sanitized, rewritten, _ = sanitize_recommendations(coach_text)
    checks.append((
        "guard: preserves in-scope coaching bullet",
        (not rewritten) and sanitized == coach_text,
        f"sanitized={sanitized!r}",
    ))

    mixed_text = (
        "Recommendations:\n"
        "- Coach driver 510245 on harsh braking (weight 4).\n"
        "- Install more speed cameras at the junction.\n"
        "- Reassign driver 510245 to less congested routes.\n"
    )
    sanitized, rewritten, findings = sanitize_recommendations(mixed_text)
    checks.append((
        "guard: mixed text keeps in-scope, drops blacklisted",
        rewritten
        and "Install more speed cameras" not in sanitized
        and "Coach driver 510245" in sanitized
        and "Reassign driver 510245" in sanitized,
        f"sanitized={sanitized!r} findings={findings!r}",
    ))

    hebrew_text = (
        "תשובה: הנהגים בסיכון.\n\n"
        "המלצות:\n"
        "- התקנת מצלמות מהירות נוספות בצמתים.\n"
    )
    sanitized, rewritten, _ = sanitize_recommendations(hebrew_text)
    checks.append((
        "guard: hebrew infrastructure bullet rewritten",
        rewritten and "התקנת מצלמות" not in sanitized and REFUSAL_HE in sanitized,
        f"sanitized={sanitized!r}",
    ))

    no_section_text = "Answer: driver X has 4 violations."
    sanitized, rewritten, _ = sanitize_recommendations(no_section_text)
    checks.append((
        "guard: no-recommendation text passes through unchanged",
        (not rewritten) and sanitized == no_section_text,
        f"sanitized={sanitized!r}",
    ))

    sys.path.insert(0, str(REPO / "ui-frontend" / "src"))
    from api import _sanitize_assistant_html  # noqa: WPS433

    script_text = "Hello<script>alert('x')</script> world"
    sanitized_script = _sanitize_assistant_html(script_text)
    checks.append((
        "sanitizer: removes <script> tag (content becomes inert text)",
        "<script" not in sanitized_script.lower()
        and "</script>" not in sanitized_script.lower(),
        f"out={sanitized_script!r}",
    ))

    img_text = "<img src=x onerror=alert(1)>profile"
    sanitized_img = _sanitize_assistant_html(img_text)
    checks.append((
        "sanitizer: strips <img> and onerror attribute",
        "<img" not in sanitized_img.lower() and "onerror" not in sanitized_img.lower(),
        f"out={sanitized_img!r}",
    ))

    rtl_text = (
        "<div dir=\"rtl\">"
        "תשובה: הנהג בסיכון גבוה.<br>"
        "המלצות: הכשרה אישית."
        "</div>"
    )
    sanitized_rtl = _sanitize_assistant_html(rtl_text)
    checks.append((
        "sanitizer: preserves outer RTL wrapper and <br> break",
        "dir=\"rtl\"" in sanitized_rtl.replace("'", '"')
        and "<br>" in sanitized_rtl.lower(),
        f"out={sanitized_rtl!r}",
    ))
    checks.append((
        "sanitizer: hebrew characters preserved through sanitization",
        any("\u0590" <= ch <= "\u05FF" for ch in sanitized_rtl),
        f"out={sanitized_rtl!r}",
    ))

    style_injection = (
        "<div dir=\"rtl\" style=\"background:url(javascript:alert(1))\">"
        "ok"
        "</div>"
    )
    sanitized_style_attr = _sanitize_assistant_html(style_injection)
    checks.append((
        "sanitizer: strips style attribute (CSS injection blocked)",
        "style=" not in sanitized_style_attr.lower()
        and "javascript" not in sanitized_style_attr.lower(),
        f"out={sanitized_style_attr!r}",
    ))

    style_tag = "<div><style>body{display:none}</style>inner</div>"
    sanitized_style = _sanitize_assistant_html(style_tag)
    checks.append((
        "sanitizer: removes <style> tag",
        "<style" not in sanitized_style.lower()
        and "</style>" not in sanitized_style.lower(),
        f"out={sanitized_style!r}",
    ))

    iframe_text = "<iframe src=javascript:alert(1)></iframe>after"
    sanitized_iframe = _sanitize_assistant_html(iframe_text)
    checks.append((
        "sanitizer: removes <iframe>",
        "<iframe" not in sanitized_iframe.lower() and "javascript" not in sanitized_iframe.lower(),
        f"out={sanitized_iframe!r}",
    ))

    from rtl_markdown import hebrew_bubble_inner_html  # noqa: WPS433

    md_list = "כותרת:\n\n- פריט א\n- פריט ב\n"
    list_html = hebrew_bubble_inner_html(md_list)
    checks.append((
        "rtl_markdown: Hebrew markdown becomes ul/li",
        "<ul" in list_html.lower() and "<li" in list_html.lower(),
        f"out={list_html!r}",
    ))
    md_ordered = "רשימה:\n\n1. ראשון\n2. שני\n"
    ol_html = hebrew_bubble_inner_html(md_ordered)
    checks.append((
        "rtl_markdown: ordered list becomes ol/li",
        "<ol" in ol_html.lower() and "<li" in ol_html.lower(),
        f"out={ol_html!r}",
    ))
    mixed = "מרחק 26,171 km וזמן 627h 35m"
    mixed_html = hebrew_bubble_inner_html(mixed)
    checks.append((
        "rtl_markdown: mixed Hebrew + numbers survives sanitization",
        "26,171" in mixed_html and "627" in mixed_html and any("\u0590" <= c <= "\u05FF" for c in mixed_html),
        f"out={mixed_html!r}",
    ))
    fenced = "```json\n{\"km\": 26171}\n```\nטקסט אחרי."
    fence_html = hebrew_bubble_inner_html(fenced)
    checks.append((
        "rtl_markdown: fenced code becomes pre/code (LTR block in UI CSS)",
        "<pre" in fence_html.lower() and "<code" in fence_html.lower() and "26171" in fence_html,
        f"out={fence_html!r}",
    ))

    from vcomm.analytics.multidim_anomaly import (  # noqa: WPS433
        MultidimRequest,
        compute_multidim_anomalies,
    )

    flat = compute_multidim_anomalies([
        MultidimRequest(
            dimension="time_of_day",
            observed_by_bucket={"03": 10},
            baseline_by_bucket={"03": [9, 10, 11, 10, 10, 10, 9, 10]},
            baseline_scope="fleet_trailing_window",
        ),
    ])
    checks.append((
        "anomaly: flat driver produces no insights",
        flat["silent_insights"] == [],
        f"out={flat!r}",
    ))

    spiky = compute_multidim_anomalies([
        MultidimRequest(
            dimension="time_of_day",
            observed_by_bucket={"03": 50},
            baseline_by_bucket={"03": [9, 10, 11, 10, 10, 10, 9, 10]},
            baseline_scope="fleet_trailing_window",
        ),
    ])
    spiky_z = spiky["silent_insights"][0]["z_score"] if spiky["silent_insights"] else 0
    checks.append((
        "anomaly: 5x spike flagged with z>2",
        len(spiky["silent_insights"]) == 1 and spiky_z > 2,
        f"out={spiky!r}",
    ))

    low_n = compute_multidim_anomalies([
        MultidimRequest(
            dimension="time_of_day",
            observed_by_bucket={"03": 50},
            baseline_by_bucket={"03": [1, 2]},
            baseline_scope="fleet_trailing_window",
        ),
    ])
    checks.append((
        "anomaly: low-confidence baseline never flagged",
        low_n["silent_insights"] == [],
        f"out={low_n!r}",
    ))

    insight_required_keys = {
        "dimension", "bucket", "observed", "baseline_mean",
        "baseline_stdev", "z_score", "confidence_n", "is_interesting",
    }
    shape_ok = all(insight_required_keys <= set(ins.keys()) for ins in spiky["silent_insights"])
    checks.append((
        "anomaly: insight shape has all required keys",
        shape_ok,
        f"insight={spiky['silent_insights']}",
    ))

    import importlib
    from vcomm.mcp_server import server as mcp_srv  # noqa: WPS433
    importlib.reload  # noqa: B018 — we rely on the caches being reset by hand below.
    mcp_srv._city_boundaries_cache = None
    tel_aviv_label = mcp_srv._coord_to_city(32.08, 34.78)
    jerusalem_label = mcp_srv._coord_to_city(31.76, 35.21)
    far_label = mcp_srv._coord_to_city(10.0, 10.0)
    null_label = mcp_srv._coord_to_city(None, None)
    checks.append((
        "city labeling: tel aviv coords -> tel_aviv",
        tel_aviv_label == "tel_aviv",
        f"got={tel_aviv_label}",
    ))
    checks.append((
        "city labeling: jerusalem coords -> jerusalem",
        jerusalem_label == "jerusalem",
        f"got={jerusalem_label}",
    ))
    checks.append((
        "city labeling: unmapped coords -> elsewhere",
        far_label == "elsewhere",
        f"got={far_label}",
    ))
    checks.append((
        "city labeling: None coords -> unknown",
        null_label == "unknown",
        f"got={null_label}",
    ))

    ok = all(passed for _, passed, _ in checks)
    for name, passed, info in checks:
        marker = "PASS" if passed else "FAIL"
        print(f"  [{marker}] {name}")
        if not passed:
            print(f"         {info}")
    print()
    print(f"Overall: {'PASS' if ok else 'FAIL'} ({sum(1 for _, p, _ in checks if p)}/{len(checks)})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
