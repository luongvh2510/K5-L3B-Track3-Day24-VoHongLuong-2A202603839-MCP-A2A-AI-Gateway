"""Tests for Bonus 2 (AG-UI): event ordering, JSON Patch state, follow-up chat, RUN_ERROR."""

from __future__ import annotations

import asyncio
import copy
import json
import sys
from pathlib import Path
from typing import Any

from ag_ui.core import RunAgentInput, UserMessage
from ag_ui.encoder import EventEncoder

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from advanced.ag_ui.app import AgUiService  # noqa: E402
from evidence_mock.server import EvidenceService  # noqa: E402
from evidence_mock.world import WORLD_VERSION, World  # noqa: E402
from student_agent.resilience import ResilientGateway, RetryPolicy  # noqa: E402


class _InProcessMockSource:
    """In-process adapter around EvidenceService with scripted transient 503 faults."""

    def __init__(self, service: EvidenceService, faults: dict[str, int] | None = None) -> None:
        self._service = service
        self._faults = dict(faults or {})

    async def list_tools(self) -> list[str]:
        return [
            "get_order", "get_order_items", "get_payments",
            "get_policy", "get_refunds", "get_shipment",
        ]

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        remaining = self._faults.get(tool_name, 0)
        if remaining > 0:
            self._faults[tool_name] = remaining - 1
            raise RuntimeError(f"MCP tool {tool_name} failed: 503 service unavailable, try again")
        dispatch = {
            "get_order": lambda: self._service.respond(
                "get_order", "order", case_id, arguments,
                lambda: self._service.order(case_id, arguments["order_id"]),
            ),
            "get_order_items": lambda: self._service.respond(
                "get_order_items", "item", case_id, arguments,
                lambda: self._service.per_order("items", "items", case_id, arguments["order_id"]),
            ),
            "get_payments": lambda: self._service.respond(
                "get_payments", "payment", case_id, arguments,
                lambda: self._service.per_order(
                    "payments", "payments", case_id, arguments["order_id"]
                ),
            ),
            "get_refunds": lambda: self._service.respond(
                "get_refunds", "refund", case_id, arguments,
                lambda: self._service.per_order(
                    "refunds", "refunds", case_id, arguments["order_id"]
                ),
            ),
            "get_shipment": lambda: self._service.respond(
                "get_shipment", "shipment", case_id, arguments,
                lambda: self._service.shipment(case_id, arguments["order_id"]),
            ),
            "get_policy": lambda: self._service.respond(
                "get_policy", "policy", case_id, arguments,
                lambda: self._service.policy(case_id, arguments["topic"]),
            ),
        }
        return await dispatch[tool_name]()


def _mock_world() -> World:
    return World(
        {
            "world_version": WORLD_VERSION,
            "orders": {
                "ord_agui_1": {
                    "order_id": "ord_agui_1",
                    "customer_id": "cust_secret_1",
                    "order_status": "canceled",
                    "order_purchase_timestamp": "2018-01-01 10:00:00",
                }
            },
            "items": {
                "ord_agui_1": [
                    {
                        "item_id": "ord_agui_1#1",
                        "product_id": "p1",
                        "seller_id": "s1",
                        "price": 100.0,
                        "freight_value": 20.5,
                        "shipping_limit_date": "2018-01-05 10:00:00",
                    }
                ]
            },
            "payments": {
                "ord_agui_1": [
                    {
                        "payment_reference": "pay_agui_01",
                        "authorization_id": "auth_1",
                        "payment_sequential": 1,
                        "payment_type": "credit_card",
                        "payment_value": 120.5,
                        "status": "captured",
                    }
                ]
            },
            "shipments": {},
            "refunds": {},
            "sellers": {"s1": {"seller_id": "s1"}},
            "customers": {"cust_secret_1": {"customer_id": "cust_secret_1", "city": "sp"}},
            "products": {"p1": {"product_id": "p1"}},
            "policies": {
                "refund": {
                    "canceled_or_unavailable_after_payment": "Refund full captured amount.",
                    "refund_line_entity": "order_id",
                }
            },
            "case_scopes": {"AGUI_CASE_001": {"order_ids": ["ord_agui_1"]}},
        }
    )


def _apply_patch(doc: dict[str, Any], ops: list[dict[str, Any]]) -> dict[str, Any]:
    state = copy.deepcopy(doc)
    for op in ops:
        parts = op["path"].lstrip("/").split("/")
        cur: Any = state
        for key in parts[:-1]:
            cur = cur[int(key)] if isinstance(cur, list) else cur[key]
        last = parts[-1]
        if op["op"] == "add":
            if isinstance(cur, list):
                if last == "-":
                    cur.append(copy.deepcopy(op["value"]))
                else:
                    cur.insert(int(last), copy.deepcopy(op["value"]))
            else:
                cur[last] = copy.deepcopy(op["value"])
        elif op["op"] == "replace":
            cur[int(last) if isinstance(cur, list) else last] = copy.deepcopy(op["value"])
        elif op["op"] == "remove":
            if isinstance(cur, list):
                cur.pop(int(last))
            else:
                del cur[last]
    return state


def _make_service(
    tmp_path: Path, *, faults: dict[str, int] | None = None, solver=None
) -> AgUiService:
    # Symlink/copy schemas so Contracts loads from tmp_path/contracts/schemas
    schemas_dst = tmp_path / "contracts" / "schemas"
    schemas_dst.mkdir(parents=True, exist_ok=True)
    for src in (ROOT / "contracts" / "schemas").glob("*.schema.json"):
        (schemas_dst / src.name).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")

    ev_service = EvidenceService(_mock_world(), audit_path=None)

    async def no_sleep(_: float) -> None:
        await asyncio.sleep(0)

    def gw_factory() -> ResilientGateway:
        source = _InProcessMockSource(ev_service, faults=faults)
        return ResilientGateway(
            source,
            RetryPolicy(max_attempts=3, base_delay=0.001, max_delay=0.005),
            sleep=no_sleep,
        )

    def case_loader(case_id: str) -> dict[str, Any]:
        return {
            "case_id": case_id,
            "channel": "chat",
            "received_at": "2018-01-03T10:00:00Z",
            "customer_id": "cust_secret_1",
            "referenced_order_ids": ["ord_agui_1"],
            "customer_message": "My order ord_agui_1 was canceled but I was still charged.",
        }

    kwargs: dict[str, Any] = {
        "gateway_factory": gw_factory,
        "case_loader": case_loader,
    }
    if solver is not None:
        kwargs["solver"] = solver
    return AgUiService(tmp_path, **kwargs)


def _run_input(
    *,
    thread_id: str,
    run_id: str,
    user_text: str,
    forwarded_props: dict[str, Any],
) -> RunAgentInput:
    return RunAgentInput(
        thread_id=thread_id,
        run_id=run_id,
        state={},
        messages=[UserMessage(id="m1", role="user", content=user_text)],
        tools=[],
        context=[],
        forwarded_props=forwarded_props,
    )


def _collect(service: AgUiService, run_input: RunAgentInput) -> list[dict[str, Any]]:
    encoder = EventEncoder()

    async def go() -> list[dict[str, Any]]:
        parsed: list[dict[str, Any]] = []
        async for ev in service.stream_events(run_input):
            chunk = encoder.encode(ev)
            assert chunk.startswith("data: ") and chunk.endswith("\n\n")
            parsed.append(json.loads(chunk[6:-2]))
        return parsed

    return asyncio.run(go())


def test_investigation_event_ordering_json_patch_and_retry_visibility(tmp_path: Path) -> None:
    service = _make_service(tmp_path, faults={"get_payments": 1})
    events = _collect(
        service,
        _run_input(
            thread_id="th_1",
            run_id="run_1",
            user_text="Investigate AGUI_CASE_001",
            forwarded_props={"mode": "investigate", "case_id": "AGUI_CASE_001"},
        ),
    )

    types = [e["type"] for e in events]
    assert types[0] == "RUN_STARTED"
    assert types[-1] == "RUN_FINISHED"
    assert "RUN_ERROR" not in types

    # Tool call lifecycle ordering & summary-only check
    tool_seq: dict[str, list[str]] = {}
    retried_seen = False
    for ev in events:
        if ev["type"].startswith("TOOL_CALL_"):
            tcid = ev["toolCallId"]
            tool_seq.setdefault(tcid, []).append(ev["type"])
            if ev["type"] == "TOOL_CALL_RESULT":
                summary = json.loads(ev["content"])
                assert set(summary) == {"evidence_ref", "domain", "found", "retries"}
                assert "cust_secret_1" not in ev["content"]
                if summary["retries"] == 1:
                    retried_seen = True
    assert tool_seq
    for seq in tool_seq.values():
        assert seq == ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END", "TOOL_CALL_RESULT"]
    assert retried_seen

    # Step pairing check
    open_steps: list[str] = []
    for ev in events:
        if ev["type"] == "STEP_STARTED":
            open_steps.append(ev["stepName"])
        elif ev["type"] == "STEP_FINISHED":
            assert ev["stepName"] in open_steps
            open_steps.remove(ev["stepName"])
    assert open_steps == []

    # Text message ordering check
    msg_seq: dict[str, list[str]] = {}
    for ev in events:
        if ev["type"].startswith("TEXT_MESSAGE_"):
            msg_seq.setdefault(ev["messageId"], []).append(ev["type"])
    assert len(msg_seq) == 1
    for seq in msg_seq.values():
        assert seq[0] == "TEXT_MESSAGE_START"
        assert seq[-1] == "TEXT_MESSAGE_END"
        assert all(t == "TEXT_MESSAGE_CONTENT" for t in seq[1:-1])
        assert len(seq) >= 3

    # Apply STATE_SNAPSHOT + all STATE_DELTA
    state: dict[str, Any] = {}
    for ev in events:
        if ev["type"] == "STATE_SNAPSHOT":
            state = copy.deepcopy(ev["snapshot"])
        elif ev["type"] == "STATE_DELTA":
            state = _apply_patch(state, ev["delta"])

    assert state["status"] == "done"
    assert state["output"]["case_id"] == "AGUI_CASE_001"
    assert state["output"]["assessment"]["primary_issue"] == "canceled_order_paid"
    timeline_types = {item["event_type"] for item in state["timeline"]}
    required = {
        "case_received",
        "task_assigned",
        "handoff",
        "verification_completed",
        "case_finalized",
    }
    assert required <= timeline_types
    # Separate trace file written; submission trace untouched
    assert (tmp_path / "traces" / "agui-trace.jsonl").is_file()
    assert not (tmp_path / "traces" / "trace.jsonl").exists()


def test_followup_chat_answers_from_investigated_output(tmp_path: Path) -> None:
    service = _make_service(tmp_path)
    _collect(
        service,
        _run_input(
            thread_id="th_chat",
            run_id="run_1",
            user_text="Investigate AGUI_CASE_001",
            forwarded_props={"mode": "investigate", "case_id": "AGUI_CASE_001"},
        ),
    )

    chat_events = _collect(
        service,
        _run_input(
            thread_id="th_chat",
            run_id="run_2",
            user_text="Hoàn bao nhiêu tiền?",
            forwarded_props={"mode": "chat"},
        ),
    )
    assert chat_events[0]["type"] == "RUN_STARTED"
    assert chat_events[-1]["type"] == "RUN_FINISHED"
    content = "".join(
        e["delta"] for e in chat_events if e["type"] == "TEXT_MESSAGE_CONTENT"
    )
    assert "120.50" in content
    assert "BRL" in content

    party_events = _collect(
        service,
        _run_input(
            thread_id="th_chat",
            run_id="run_3",
            user_text="Ai chịu trách nhiệm?",
            forwarded_props={"mode": "chat"},
        ),
    )
    party_answer = "".join(
        e["delta"] for e in party_events if e["type"] == "TEXT_MESSAGE_CONTENT"
    )
    assert "platform" in party_answer


def test_solver_exception_terminates_cleanly_with_run_error(tmp_path: Path) -> None:
    async def broken_solver(case: dict[str, Any], gateway: Any, trace: Any) -> dict[str, Any]:
        del case, gateway, trace
        raise NotImplementedError("solver not ready")

    service = _make_service(tmp_path, solver=broken_solver)
    events = _collect(
        service,
        _run_input(
            thread_id="th_err",
            run_id="run_err",
            user_text="Investigate AGUI_CASE_001",
            forwarded_props={"mode": "investigate", "case_id": "AGUI_CASE_001"},
        ),
    )
    types = [e["type"] for e in events]
    assert types[0] == "RUN_STARTED"
    assert types[-1] == "RUN_ERROR"
    assert "RUN_FINISHED" not in types
    assert "NotImplementedError" in events[-1]["message"]
