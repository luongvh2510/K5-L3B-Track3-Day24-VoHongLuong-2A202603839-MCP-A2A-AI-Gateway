"""In-process MCP client tests for Bonus 1 (`case-review` MCP Apps server)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from mcp import Client
from mcp.server.apps import APP_MIME_TYPE

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from advanced.mcp_apps.server import REVIEW_URI, build_case_review_server  # noqa: E402


def _seed_workspace(tmp_path: Path) -> tuple[str, str]:
    linked_ref = "ev_MOCK_" + "a" * 24
    unlinked_ref = "ev_MOCK_" + "b" * 24
    out_dir = tmp_path / "outputs"
    out_dir.mkdir(parents=True)
    case_out = {
        "schema_version": "day24-l3a-output-v2",
        "case_id": "L3A_MOCK_022",
        "assessment": {
            "primary_issue": "late_delivery_seller",
            "case_status": "action_required",
            "confidence": 0.85,
        },
        "affected_entities": {
            "order_ids": ["ord_1"],
            "item_ids": ["ord_1#1"],
            "seller_ids": ["sel_1"],
            "payment_references": [],
            "shipment_ids": ["shp_1"],
        },
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": "SELLER_LATE_HANDOFF", "rank": 1}],
            "responsible_parties": [{"party_type": "seller", "party_id": "sel_1"}],
        },
        "evidence_refs": [linked_ref, unlinked_ref],
        "data_conflicts": [
            {
                "field": "delivered_at",
                "sources": ["order", "shipment"],
                "selected_source": "shipment",
                "resolution_code": "AUTHORITATIVE_SHIPMENT_TRACKING",
            }
        ],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": 32.65,
            "refund_lines": [
                {
                    "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                    "amount_brl": 32.65,
                    "entity_id": "ord_1",
                }
            ],
        },
        "resolution_actions": ["ISSUE_FREIGHT_REFUND"],
    }
    (out_dir / "L3A_MOCK_022.json").write_text(json.dumps(case_out), encoding="utf-8")

    trace_dir = tmp_path / "traces"
    trace_dir.mkdir(parents=True)
    trace_events = [
        {
            "schema_version": "day24-trace-event-v1",
            "event_id": "evt_" + "1" * 18,
            "case_id": "L3A_MOCK_022",
            "event_type": "case_received",
            "occurred_at": "2026-12-10T07:00:00Z",
            "actor": "coordinator",
        },
        {
            "schema_version": "day24-trace-event-v1",
            "event_id": "evt_" + "2" * 18,
            "case_id": "L3A_MOCK_022",
            "event_type": "tool_result_consumed",
            "occurred_at": "2026-12-10T07:00:01Z",
            "actor": "order-agent",
            "tool_name": "get_order",
            "evidence_refs": [linked_ref],
        },
        {
            "schema_version": "day24-trace-event-v1",
            "event_id": "evt_" + "3" * 18,
            "case_id": "L3A_MOCK_022",
            "event_type": "verification_completed",
            "occurred_at": "2026-12-10T07:00:02Z",
            "actor": "verifier",
            "decision_code": "PASS",
        },
    ]
    (trace_dir / "trace.jsonl").write_text(
        "\n".join(json.dumps(e) for e in trace_events) + "\n", encoding="utf-8"
    )
    return linked_ref, unlinked_ref


def test_list_tools_and_ui_resource_metadata(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    server = build_case_review_server(tmp_path)

    async def scenario() -> None:
        async with Client(server) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert {"review_case", "flag_case", "list_cases", "list_flagged"} <= set(tools)
            assert tools["review_case"].meta["ui"]["resourceUri"] == REVIEW_URI
            assert tools["flag_case"].meta["ui"]["visibility"] == ["app"]

            resource = await client.read_resource(REVIEW_URI)
            assert len(resource.contents) == 1
            item = resource.contents[0]
            assert item.mime_type == APP_MIME_TYPE
            html = item.text
            assert "ui/initialize" in html
            assert "event.source !== window.parent" in html
            assert "innerHTML" not in html
            assert "https://" not in html and "http://" not in html

    asyncio.run(scenario())


def test_review_case_detects_unlinked_evidence_and_returns_text(tmp_path: Path) -> None:
    linked_ref, unlinked_ref = _seed_workspace(tmp_path)
    server = build_case_review_server(tmp_path)

    async def scenario() -> None:
        async with Client(server) as client:
            res = await client.call_tool("review_case", {"case_id": "L3A_MOCK_022"})
            assert not res.is_error
            assert res.content and "L3A_MOCK_022" in res.content[0].text
            sc = res.structured_content
            assert sc["case_id"] == "L3A_MOCK_022"
            assert sc["unlinked_evidence_refs"] == [unlinked_ref]
            by_ref = {r["evidence_ref"]: r for r in sc["evidence_refs"]}
            assert by_ref[linked_ref]["linked"] is True
            assert by_ref[linked_ref]["consumed_by"] == ["order-agent"]
            assert by_ref[unlinked_ref]["linked"] is False
            assert by_ref[unlinked_ref]["status"] == "không liên kết"
            assert len(sc["timeline"]) == 3

    asyncio.run(scenario())


def test_path_traversal_and_bad_reason_code_are_rejected(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    server = build_case_review_server(tmp_path)

    async def scenario() -> None:
        async with Client(server) as client:
            for bad_id in ("../secrets", "../../etc/passwd", "bad/case", "a"):
                res = await client.call_tool("review_case", {"case_id": bad_id})
                assert res.is_error
                res_flag = await client.call_tool(
                    "flag_case", {"case_id": bad_id, "reason_code": "NEEDS_AUDIT"}
                )
                assert res_flag.is_error

            for bad_reason in ("lowercase_bad", "OK", "1BAD_START", "HAS SPACE"):
                res = await client.call_tool(
                    "flag_case", {"case_id": "L3A_MOCK_022", "reason_code": bad_reason}
                )
                assert res.is_error

    asyncio.run(scenario())


def test_flag_case_is_idempotent_and_never_modifies_outputs(tmp_path: Path) -> None:
    _seed_workspace(tmp_path)
    output_file = tmp_path / "outputs" / "L3A_MOCK_022.json"
    before_bytes = output_file.read_bytes()
    server = build_case_review_server(tmp_path)

    async def scenario() -> None:
        async with Client(server) as client:
            first = await client.call_tool(
                "flag_case", {"case_id": "L3A_MOCK_022", "reason_code": "DATA_CONFLICT_CHECK"}
            )
            assert not first.is_error
            assert first.structured_content["created"] is True

            second = await client.call_tool(
                "flag_case", {"case_id": "L3A_MOCK_022", "reason_code": "DATA_CONFLICT_CHECK"}
            )
            assert not second.is_error
            assert second.structured_content["created"] is False

            listed = await client.call_tool("list_flagged", {})
            assert listed.structured_content["count"] == 1

            cases = await client.call_tool("list_cases", {})
            assert cases.structured_content["count"] == 1
            assert cases.structured_content["cases"][0]["flagged"] is True

    asyncio.run(scenario())
    flags_lines = (tmp_path / "review" / "flags.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(flags_lines) == 1
    assert output_file.read_bytes() == before_bytes
