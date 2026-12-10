"""Multi-agent e-commerce complaint investigation workflow for Day 24 (L3A).

Architecture:
- Coordinator: parses the complaint (via optional LLM gateway with deterministic rule fallback),
  dispatches specialist agents, and synthesizes a draft resolution from verified evidence.
- Specialist agents (scoped tool ownership):
  - order-agent:    get_order, get_order_items, get_seller
  - payment-agent:  get_payments
  - shipment-agent: get_shipment
  - refund-agent:   get_refunds
  - policy-agent:   get_policy
- Verifier (no MCP calls): checks cross-field invariants, evidence provenance/linkage, entity
  scope, financial totals, and confidence bounds; downgrades to insufficient_evidence if any
  invariant fails.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .llm_gateway import LLMGateway, build_llm_gateway_from_env, json_object_validator
from .resilience import ResilientGateway
from .trace import TraceWriter

TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
MONEY_TOLERANCE_BRL = 0.01

PAYMENT_KEYWORDS = (
    "charged",
    "charge",
    "double charge",
    "payment",
    "payments",
    "amount taken",
    "more than the price",
    "overcharge",
    "statement",
)
DELIVERY_KEYWORDS = (
    "late",
    "arrived",
    "promised date",
    "never received",
    "package",
    "shipping",
    "delivery",
)
REFUND_KEYWORDS = (
    "refund",
    "canceled",
    "cancelled",
    "out of stock",
    "unavailable",
)

_LLM_GATEWAY: LLMGateway | None = None


def _get_llm_gateway() -> LLMGateway:
    global _LLM_GATEWAY
    if _LLM_GATEWAY is None:
        _LLM_GATEWAY = build_llm_gateway_from_env()
    return _LLM_GATEWAY


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    if "T" in text:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).replace(tzinfo=None)
    return datetime.strptime(text, TIMESTAMP_FORMAT)


def _round_brl(value: float) -> float:
    return round(float(value) + 1e-9, 2)


def classify_complaint_intent(message: str) -> str:
    """Deterministic keyword classifier for customer complaint routing."""
    text = (message or "").lower()
    has_payment = any(keyword in text for keyword in PAYMENT_KEYWORDS)
    has_delivery = any(keyword in text for keyword in DELIVERY_KEYWORDS)
    has_refund = any(keyword in text for keyword in REFUND_KEYWORDS)
    if has_delivery and not has_payment:
        return "delivery"
    if has_payment and not has_delivery:
        return "payment"
    if has_refund:
        return "refund_or_status"
    return "general"


async def infer_complaint_intent(case: dict[str, Any]) -> str:
    """Infer complaint intent via optional LLM gateway, always backed by deterministic rules."""
    message = str(case.get("customer_message", ""))
    rule_intent = classify_complaint_intent(message)
    llm = _get_llm_gateway()
    if not llm.providers:
        return rule_intent

    valid_intents = {"delivery", "payment", "refund_or_status", "general"}

    def _validate(text: str) -> dict[str, Any]:
        parsed = json_object_validator("intent")(text)
        if parsed.get("intent") not in valid_intents:
            raise ValueError(f"unsupported intent: {parsed.get('intent')!r}")
        return parsed

    result = await llm.complete(
        system=(
            "Classify the customer complaint into one JSON object "
            '{"intent": "delivery" | "payment" | "refund_or_status" | "general"}.'
        ),
        prompt=message,
        validate=_validate,
        fallback=lambda: {"intent": rule_intent},
    )
    return str(result.parsed["intent"])


@dataclass
class EvidenceLedger:
    """Tracks every MCP evidence object received and consumed within a single case."""

    case_id: str
    trace: TraceWriter
    by_ref: dict[str, dict[str, Any]] = field(default_factory=dict)
    consumed_refs: set[str] = field(default_factory=set)
    cited_refs: list[str] = field(default_factory=list)
    policy_topics_consumed: set[str] = field(default_factory=set)

    def record(self, actor: str, tool_name: str, evidence: dict[str, Any]) -> str:
        ref = str(evidence["evidence_ref"])
        self.by_ref[ref] = evidence
        if ref not in self.consumed_refs:
            self.trace.emit(
                case_id=self.case_id,
                event_type="tool_result_consumed",
                actor=actor,
                tool_name=tool_name,
                evidence_refs=[ref],
            )
            self.consumed_refs.add(ref)
        if tool_name == "get_policy":
            topic = evidence.get("data", {}).get("topic")
            if isinstance(topic, str):
                self.policy_topics_consumed.add(topic)
        return ref

    def cite(self, ref: str) -> None:
        if ref in self.consumed_refs and ref not in self.cited_refs:
            self.cited_refs.append(ref)


class _BaseAgent:
    actor: str = "agent"
    allowed_tools: frozenset[str] = frozenset()

    def __init__(self, gateway: ResilientGateway, ledger: EvidenceLedger) -> None:
        self.gateway = gateway
        self.ledger = ledger

    async def _call_tool(self, tool_name: str, **arguments: str) -> tuple[dict[str, Any], str]:
        if tool_name not in self.allowed_tools:
            raise PermissionError(f"{self.actor} is not allowed to call tool {tool_name!r}")
        evidence = await self.gateway.call(
            tool_name, case_id=self.ledger.case_id, **arguments
        )
        ref = self.ledger.record(self.actor, tool_name, evidence)
        return evidence["data"], ref

    def handoff(
        self, decision_code: str, *, evidence_refs: list[str] | None = None
    ) -> None:
        self.ledger.trace.emit(
            case_id=self.ledger.case_id,
            event_type="handoff",
            actor=self.actor,
            target="coordinator",
            decision_code=decision_code,
            evidence_refs=evidence_refs,
        )


class OrderAgent(_BaseAgent):
    actor = "order-agent"
    allowed_tools = frozenset({"get_order", "get_order_items", "get_seller"})

    async def lookup_order(self, order_id: str) -> tuple[dict[str, Any], str]:
        data, ref = await self._call_tool("get_order", order_id=order_id)
        found = bool(data.get("found", True))
        decision = (
            f"ORDER_{str(data.get('order_status', 'FOUND')).upper()}"
            if found
            else "ORDER_NOT_FOUND"
        )
        self.handoff(decision, evidence_refs=[ref])
        return data, ref

    async def lookup_items(
        self, order_id: str, *, fetch_sellers: bool = False
    ) -> tuple[list[dict[str, Any]], str, list[str]]:
        data, ref = await self._call_tool("get_order_items", order_id=order_id)
        items = list(data.get("items", []))
        seller_refs: list[str] = []
        if fetch_sellers and items:
            for seller_id in sorted({str(item["seller_id"]) for item in items}):
                _, seller_ref = await self._call_tool("get_seller", seller_id=seller_id)
                seller_refs.append(seller_ref)
        decision = "ORDER_ITEMS_FOUND" if items else "ORDER_ITEMS_EMPTY"
        self.handoff(decision, evidence_refs=[ref, *seller_refs])
        return items, ref, seller_refs


class PaymentAgent(_BaseAgent):
    actor = "payment-agent"
    allowed_tools = frozenset({"get_payments"})

    async def inspect_payments(
        self, order_id: str, items_total: float | None = None
    ) -> tuple[dict[str, Any], str]:
        data, ref = await self._call_tool("get_payments", order_id=order_id)
        payments = list(data.get("payments", []))
        captured = [p for p in payments if p.get("status") == "captured"]
        captured_total = _round_brl(sum(float(p["payment_value"]) for p in captured))

        duplicate_capture = self._find_duplicate_capture(captured)
        if duplicate_capture is not None:
            verdict = "DUPLICATE_CAPTURE"
        elif items_total is not None and captured_total - items_total > MONEY_TOLERANCE_BRL:
            verdict = "PAYMENT_OVERCHARGE"
        elif (
            items_total is not None
            and len(captured) > 1
            and abs(captured_total - items_total) <= MONEY_TOLERANCE_BRL
        ):
            verdict = "VALID_SPLIT_PAYMENT"
        elif captured_total > 0:
            verdict = "PAYMENTS_CAPTURED"
        else:
            verdict = "NO_CAPTURED_PAYMENT"

        self.handoff(verdict, evidence_refs=[ref])
        return {
            "payments": payments,
            "captured": captured,
            "captured_total": captured_total,
            "duplicate_capture": duplicate_capture,
            "verdict": verdict,
        }, ref

    @staticmethod
    def _find_duplicate_capture(captured: list[dict[str, Any]]) -> dict[str, Any] | None:
        seen: dict[tuple[str, float], dict[str, Any]] = {}
        ordered = sorted(captured, key=lambda p: int(p.get("payment_sequential", 0)))
        for payment in ordered:
            auth_id = str(payment.get("authorization_id") or "")
            amount = _round_brl(float(payment["payment_value"]))
            key = (auth_id, amount)
            if auth_id and key in seen:
                return payment
            if auth_id:
                seen[key] = payment
        return None


class ShipmentAgent(_BaseAgent):
    actor = "shipment-agent"
    allowed_tools = frozenset({"get_shipment"})

    async def inspect_shipment(
        self, order_id: str, order_data: dict[str, Any]
    ) -> tuple[dict[str, Any], str]:
        data, ref = await self._call_tool("get_shipment", order_id=order_id)
        found = bool(data.get("found", True))
        order_delivered = order_data.get("order_delivered_customer_date")
        ship_delivered = data.get("delivered_at") if found else None
        has_conflict = bool(
            found and order_delivered and ship_delivered and order_delivered != ship_delivered
        )
        decision = (
            "SHIPMENT_CONFLICT_DETECTED"
            if has_conflict
            else ("SHIPMENT_FOUND" if found else "SHIPMENT_NOT_FOUND")
        )
        self.handoff(decision, evidence_refs=[ref])
        return {
            "shipment": data,
            "found": found,
            "order_delivered": order_delivered,
            "ship_delivered": ship_delivered,
            "has_conflict": has_conflict,
        }, ref


class RefundAgent(_BaseAgent):
    actor = "refund-agent"
    allowed_tools = frozenset({"get_refunds"})

    async def inspect_refunds(self, order_id: str) -> tuple[list[dict[str, Any]], str]:
        data, ref = await self._call_tool("get_refunds", order_id=order_id)
        refunds = list(data.get("refunds", []))
        if not refunds:
            decision = "NO_REFUND_RECORD"
        elif any(r.get("status") == "failed" for r in refunds):
            decision = "REFUND_FAILED_FOUND"
        elif any(r.get("status") == "pending" for r in refunds):
            decision = "REFUND_PENDING_FOUND"
        else:
            decision = "REFUNDS_FOUND"
        self.handoff(decision, evidence_refs=[ref])
        return refunds, ref


class PolicyAgent(_BaseAgent):
    actor = "policy-agent"
    allowed_tools = frozenset({"get_policy"})

    async def consult(self, topic: str, decision_code: str) -> tuple[dict[str, Any], str]:
        data, ref = await self._call_tool("get_policy", topic=topic)
        self.ledger.trace.emit(
            case_id=self.ledger.case_id,
            event_type="policy_decided",
            actor=self.actor,
            decision_code=decision_code,
            evidence_refs=[ref],
        )
        self.handoff(decision_code, evidence_refs=[ref])
        return data, ref


class VerifierAgent:
    """Validates cross-field invariants without calling any MCP tools."""

    actor = "verifier"

    def verify(
        self,
        draft: dict[str, Any],
        *,
        case_id: str,
        ledger: EvidenceLedger,
        observed_entities: dict[str, set[str]],
    ) -> dict[str, Any]:
        violations: list[str] = []

        if draft.get("schema_version") != OUTPUT_SCHEMA_VERSION:
            violations.append("SCHEMA_VERSION_MISMATCH")
        if draft.get("case_id") != case_id:
            violations.append("CASE_ID_MISMATCH")

        refs = list(draft.get("evidence_refs", []))
        if not refs:
            violations.append("MISSING_EVIDENCE_REFS")
        elif any(ref not in ledger.consumed_refs for ref in refs):
            violations.append("UNCONSUMED_EVIDENCE_REF")

        assessment = draft.get("assessment", {})
        primary_issue = assessment.get("primary_issue")
        case_status = assessment.get("case_status")
        confidence = float(assessment.get("confidence", -1.0))
        if not (0.0 <= confidence <= 1.0):
            violations.append("CONFIDENCE_OUT_OF_RANGE")

        fin = draft.get("financial_resolution", {})
        refund_brl = _round_brl(float(fin.get("recommended_refund_brl", -1.0)))
        refund_lines = list(fin.get("refund_lines", []))
        lines_sum = _round_brl(sum(float(line["amount_brl"]) for line in refund_lines))
        if fin.get("currency") != "BRL" or refund_brl < 0:
            violations.append("INVALID_FINANCIAL_RESOLUTION")
        if abs(lines_sum - refund_brl) > MONEY_TOLERANCE_BRL:
            violations.append("REFUND_LINES_SUM_MISMATCH")

        actions = list(draft.get("resolution_actions", []))
        if len(actions) != len(set(actions)):
            violations.append("DUPLICATE_RESOLUTION_ACTIONS")

        if case_status == "no_action":
            if refund_brl != 0.0 or refund_lines:
                violations.append("NO_ACTION_WITH_REFUND")
            if any("REFUND" in action for action in actions):
                violations.append("NO_ACTION_WITH_REFUND_ACTION")
        elif case_status == "action_required" and not actions:
            violations.append("ACTION_REQUIRED_WITHOUT_ACTIONS")

        if primary_issue == "insufficient_evidence":
            if case_status != "needs_investigation" or refund_brl != 0.0 or refund_lines:
                violations.append("INSUFFICIENT_EVIDENCE_INVALID_RESOLUTION")
            if confidence > 0.4:
                violations.append("INSUFFICIENT_EVIDENCE_HIGH_CONFIDENCE")

        entities = draft.get("affected_entities", {})
        for key in (
            "order_ids",
            "item_ids",
            "seller_ids",
            "payment_references",
            "shipment_ids",
        ):
            values = set(entities.get(key, []))
            if not values.issubset(observed_entities.get(key, set())):
                violations.append(f"UNOBSERVED_ENTITY_{key.upper()}")

        parties = draft.get("root_cause_analysis", {}).get("responsible_parties", [])
        seller_ids = set(entities.get("seller_ids", []))
        for party in parties:
            if party.get("party_type") == "seller":
                pid = party.get("party_id")
                if not pid or pid not in seller_ids:
                    violations.append("SELLER_RESPONSIBILITY_MISMATCH")
        if primary_issue == "late_delivery_seller" and not any(
            p.get("party_type") == "seller" for p in parties
        ):
            violations.append("MISSING_LATE_SELLER_PARTY")

        conflicts = list(draft.get("data_conflicts", []))
        for conflict in conflicts:
            sources = conflict.get("sources", [])
            if len(sources) < 2 or conflict.get("selected_source") not in sources:
                violations.append("INVALID_DATA_CONFLICT")
        if conflicts and "data_sources" not in ledger.policy_topics_consumed:
            violations.append("CONFLICT_WITHOUT_DATA_SOURCES_POLICY")

        if violations:
            valid_refs = [ref for ref in ledger.cited_refs if ref in ledger.consumed_refs]
            downgraded = _build_output(
                case_id=case_id,
                primary_issue="insufficient_evidence",
                case_status="needs_investigation",
                confidence=0.25,
                affected_entities=_empty_entities(),
                cause_code=f"VERIFIER_{violations[0]}"[:80],
                responsible_parties=[{"party_type": "unknown", "party_id": None}],
                evidence_refs=valid_refs,
                data_conflicts=[],
                recommended_refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
            )
            ledger.trace.emit(
                case_id=case_id,
                event_type="verification_completed",
                actor=self.actor,
                decision_code=f"DOWNGRADED_{violations[0]}"[:80],
                evidence_refs=valid_refs[:20],
                attributes={"passed": False, "violation_count": len(violations)},
            )
            return downgraded

        ledger.trace.emit(
            case_id=case_id,
            event_type="verification_completed",
            actor=self.actor,
            decision_code="PASS",
            evidence_refs=refs[:20],
            attributes={"passed": True, "confidence": confidence},
        )
        return draft


def _empty_entities() -> dict[str, list[str]]:
    return {
        "order_ids": [],
        "item_ids": [],
        "seller_ids": [],
        "payment_references": [],
        "shipment_ids": [],
    }


def _build_output(
    *,
    case_id: str,
    primary_issue: str,
    case_status: str,
    confidence: float,
    affected_entities: dict[str, list[str]],
    cause_code: str,
    responsible_parties: list[dict[str, str | None]],
    evidence_refs: list[str],
    data_conflicts: list[dict[str, Any]],
    recommended_refund_brl: float,
    refund_lines: list[dict[str, Any]],
    resolution_actions: list[str],
) -> dict[str, Any]:
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": case_id,
        "assessment": {
            "primary_issue": primary_issue,
            "case_status": case_status,
            "confidence": round(confidence, 4),
        },
        "affected_entities": affected_entities,
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": cause_code, "rank": 1}],
            "responsible_parties": responsible_parties,
        },
        "evidence_refs": list(dict.fromkeys(evidence_refs)),
        "data_conflicts": data_conflicts,
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": _round_brl(recommended_refund_brl),
            "refund_lines": refund_lines,
        },
        "resolution_actions": list(dict.fromkeys(resolution_actions)),
    }


class Coordinator:
    """Orchestrates specialist agents and verifier for a single customer complaint case."""

    def __init__(self, gateway: ResilientGateway, trace: TraceWriter) -> None:
        self.gateway = gateway
        self.trace = trace
        self.verifier = VerifierAgent()

    def _assign(self, case_id: str, target: str, decision_code: str) -> None:
        self.trace.emit(
            case_id=case_id,
            event_type="task_assigned",
            actor="coordinator",
            target=target,
            decision_code=decision_code,
        )

    async def solve(self, case: dict[str, Any]) -> dict[str, Any]:
        case_id = str(case["case_id"])
        referenced_orders = list(case.get("referenced_order_ids") or [])
        ledger = EvidenceLedger(case_id=case_id, trace=self.trace)
        observed: dict[str, set[str]] = {
            "order_ids": set(),
            "item_ids": set(),
            "seller_ids": set(),
            "payment_references": set(),
            "shipment_ids": set(),
        }

        if not referenced_orders:
            draft = _build_output(
                case_id=case_id,
                primary_issue="insufficient_evidence",
                case_status="needs_investigation",
                confidence=0.25,
                affected_entities=_empty_entities(),
                cause_code="MISSING_ORDER_REFERENCE",
                responsible_parties=[{"party_type": "unknown", "party_id": None}],
                evidence_refs=[],
                data_conflicts=[],
                recommended_refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
            )
            return self.verifier.verify(
                draft, case_id=case_id, ledger=ledger, observed_entities=observed
            )

        order_id = str(referenced_orders[0])
        intent = await infer_complaint_intent(case)

        order_agent = OrderAgent(self.gateway, ledger)
        payment_agent = PaymentAgent(self.gateway, ledger)
        shipment_agent = ShipmentAgent(self.gateway, ledger)
        refund_agent = RefundAgent(self.gateway, ledger)
        policy_agent = PolicyAgent(self.gateway, ledger)

        # 1. Verify order existence and header status via order-agent.
        self._assign(case_id, order_agent.actor, "LOOKUP_ORDER")
        order_data, order_ref = await order_agent.lookup_order(order_id)
        ledger.cite(order_ref)

        if not order_data.get("found", True):
            draft = _build_output(
                case_id=case_id,
                primary_issue="insufficient_evidence",
                case_status="needs_investigation",
                confidence=0.3,
                affected_entities=_empty_entities(),
                cause_code="ORDER_NOT_FOUND_IN_SOURCE_SYSTEM",
                responsible_parties=[{"party_type": "unknown", "party_id": None}],
                evidence_refs=ledger.cited_refs,
                data_conflicts=[],
                recommended_refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
            )
            return self.verifier.verify(
                draft, case_id=case_id, ledger=ledger, observed_entities=observed
            )

        observed["order_ids"].add(order_id)
        order_status = str(order_data.get("order_status") or "")
        customer_id = order_data.get("customer_id")

        # 2. Route by verified order state (never trust customer claims blindly).
        if order_status == "canceled":
            draft = await self._handle_canceled(
                case=case,
                order_id=order_id,
                customer_id=customer_id,
                ledger=ledger,
                observed=observed,
                refund_agent=refund_agent,
                payment_agent=payment_agent,
                policy_agent=policy_agent,
            )
        elif order_status == "unavailable":
            draft = await self._handle_unavailable(
                case_id=case_id,
                order_id=order_id,
                customer_id=customer_id,
                ledger=ledger,
                observed=observed,
                order_agent=order_agent,
                payment_agent=payment_agent,
                policy_agent=policy_agent,
            )
        elif intent == "payment":
            draft = await self._handle_payment_complaint(
                case_id=case_id,
                order_id=order_id,
                customer_id=customer_id,
                ledger=ledger,
                observed=observed,
                order_agent=order_agent,
                payment_agent=payment_agent,
                policy_agent=policy_agent,
            )
        elif intent == "delivery":
            draft = await self._handle_delivery_complaint(
                case_id=case_id,
                order_id=order_id,
                order_data=order_data,
                customer_id=customer_id,
                ledger=ledger,
                observed=observed,
                order_agent=order_agent,
                shipment_agent=shipment_agent,
                policy_agent=policy_agent,
            )
        else:
            # General/ambiguous active order: inspect payments first, then shipment.
            draft = await self._handle_general_active(
                case_id=case_id,
                order_id=order_id,
                order_data=order_data,
                customer_id=customer_id,
                ledger=ledger,
                observed=observed,
                order_agent=order_agent,
                payment_agent=payment_agent,
                shipment_agent=shipment_agent,
                policy_agent=policy_agent,
            )

        return self.verifier.verify(
            draft, case_id=case_id, ledger=ledger, observed_entities=observed
        )

    async def _handle_canceled(
        self,
        *,
        case: dict[str, Any],
        order_id: str,
        customer_id: str | None,
        ledger: EvidenceLedger,
        observed: dict[str, set[str]],
        refund_agent: RefundAgent,
        payment_agent: PaymentAgent,
        policy_agent: PolicyAgent,
    ) -> dict[str, Any]:
        case_id = str(case["case_id"])
        self._assign(case_id, refund_agent.actor, "CHECK_REFUNDS")
        refunds, refund_ref = await refund_agent.inspect_refunds(order_id)
        ledger.cite(refund_ref)

        if refunds:
            for refund in refunds:
                pay_ref = refund.get("payment_reference")
                if pay_ref:
                    observed["payment_references"].add(str(pay_ref))

            failed_refunds = [r for r in refunds if r.get("status") == "failed"]
            pending_refunds = [r for r in refunds if r.get("status") == "pending"]

            if failed_refunds:
                self._assign(case_id, policy_agent.actor, "CHECK_REFUND_SLA_POLICY")
                _, policy_ref = await policy_agent.consult(
                    "refund_sla", "APPLY_FAILED_REFUND_REISSUE"
                )
                ledger.cite(policy_ref)

                lines = [
                    {
                        "reason_code": "FAILED_REFUND_REISSUE",
                        "amount_brl": _round_brl(float(r["amount"])),
                        "entity_id": str(r["refund_id"]),
                    }
                    for r in failed_refunds
                ]
                total_reissue = _round_brl(sum(line["amount_brl"] for line in lines))
                entities = _empty_entities()
                entities["order_ids"] = [order_id]
                entities["payment_references"] = sorted(
                    {
                        str(r["payment_reference"])
                        for r in failed_refunds
                        if r.get("payment_reference")
                    }
                )
                return _build_output(
                    case_id=case_id,
                    primary_issue="refund_failed",
                    case_status="action_required",
                    confidence=0.95,
                    affected_entities=entities,
                    cause_code="REFUND_PAYOUT_FAILED_BY_PROVIDER",
                    responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                    evidence_refs=ledger.cited_refs,
                    data_conflicts=[],
                    recommended_refund_brl=total_reissue,
                    refund_lines=lines,
                    resolution_actions=[
                        "REISSUE_FAILED_REFUND",
                        "ESCALATE_TO_PAYMENT_PROVIDER",
                    ],
                )

            if pending_refunds:
                self._assign(case_id, policy_agent.actor, "CHECK_REFUND_SLA_POLICY")
                _, policy_ref = await policy_agent.consult(
                    "refund_sla", "APPLY_PENDING_WITHIN_SLA"
                )
                ledger.cite(policy_ref)

                received_dt = _parse_timestamp(case.get("received_at"))
                within_sla = all(
                    (
                        received_dt is None
                        or _parse_timestamp(r.get("expected_by")) is None
                        or received_dt <= _parse_timestamp(r.get("expected_by"))  # type: ignore[operator]
                    )
                    for r in pending_refunds
                )
                entities = _empty_entities()
                entities["order_ids"] = [order_id]
                entities["payment_references"] = sorted(
                    {
                        str(r["payment_reference"])
                        for r in pending_refunds
                        if r.get("payment_reference")
                    }
                )
                return _build_output(
                    case_id=case_id,
                    primary_issue="refund_pending",
                    case_status="no_action" if within_sla else "needs_investigation",
                    confidence=0.95 if within_sla else 0.75,
                    affected_entities=entities,
                    cause_code=(
                        "REFUND_PROCESSING_WITHIN_SLA"
                        if within_sla
                        else "REFUND_PENDING_BEYOND_SLA"
                    ),
                    responsible_parties=[{"party_type": "platform", "party_id": None}],
                    evidence_refs=ledger.cited_refs,
                    data_conflicts=[],
                    recommended_refund_brl=0.0,
                    refund_lines=[],
                    resolution_actions=(
                        ["INFORM_CUSTOMER_EXPECTED_DATE"]
                        if within_sla
                        else ["ESCALATE_OVERDUE_PENDING_PAYOUT"]
                    ),
                )

        # Canceled order with no refund record: inspect captured payments.
        self._assign(case_id, payment_agent.actor, "CHECK_PAYMENTS")
        pay_info, pay_ref = await payment_agent.inspect_payments(order_id)
        ledger.cite(pay_ref)

        captured_refs = [str(p["payment_reference"]) for p in pay_info["captured"]]
        observed["payment_references"].update(captured_refs)

        self._assign(case_id, policy_agent.actor, "CHECK_REFUND_POLICY")
        _, policy_ref = await policy_agent.consult("refund", "APPLY_CANCELED_FULL_REFUND")
        ledger.cite(policy_ref)

        captured_total = float(pay_info["captured_total"])
        entities = _empty_entities()
        entities["order_ids"] = [order_id]
        entities["payment_references"] = captured_refs

        if captured_total > 0:
            return _build_output(
                case_id=case_id,
                primary_issue="canceled_order_paid",
                case_status="action_required",
                confidence=0.95,
                affected_entities=entities,
                cause_code="CANCELED_ORDER_UNREFUNDED_PAYMENT",
                responsible_parties=[{"party_type": "platform", "party_id": None}],
                evidence_refs=ledger.cited_refs,
                data_conflicts=[],
                recommended_refund_brl=captured_total,
                refund_lines=[
                    {
                        "reason_code": "CANCELED_ORDER_FULL_REFUND",
                        "amount_brl": captured_total,
                        "entity_id": order_id,
                    }
                ],
                resolution_actions=["ISSUE_FULL_REFUND"],
            )

        return _build_output(
            case_id=case_id,
            primary_issue="unsupported_claim",
            case_status="no_action",
            confidence=0.9,
            affected_entities=entities,
            cause_code="NO_CAPTURED_PAYMENT_ON_CANCELED_ORDER",
            responsible_parties=[{"party_type": "customer", "party_id": customer_id}],
            evidence_refs=ledger.cited_refs,
            data_conflicts=[],
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["DENY_CLAIM_NO_CHARGE_CAPTURED"],
        )

    async def _handle_unavailable(
        self,
        *,
        case_id: str,
        order_id: str,
        customer_id: str | None,
        ledger: EvidenceLedger,
        observed: dict[str, set[str]],
        order_agent: OrderAgent,
        payment_agent: PaymentAgent,
        policy_agent: PolicyAgent,
    ) -> dict[str, Any]:
        # Per policy & guide: inspect items (empty items[] is valid evidence; do not invent seller).
        self._assign(case_id, order_agent.actor, "LOOKUP_ORDER_ITEMS")
        items, items_ref, seller_refs = await order_agent.lookup_items(
            order_id, fetch_sellers=True
        )
        ledger.cite(items_ref)
        for sref in seller_refs:
            ledger.cite(sref)

        item_ids = [str(item["item_id"]) for item in items]
        seller_ids = sorted({str(item["seller_id"]) for item in items})
        observed["item_ids"].update(item_ids)
        observed["seller_ids"].update(seller_ids)

        self._assign(case_id, payment_agent.actor, "CHECK_PAYMENTS")
        pay_info, pay_ref = await payment_agent.inspect_payments(order_id)
        ledger.cite(pay_ref)

        captured_refs = [str(p["payment_reference"]) for p in pay_info["captured"]]
        observed["payment_references"].update(captured_refs)

        self._assign(case_id, policy_agent.actor, "CHECK_REFUND_POLICY")
        _, policy_ref = await policy_agent.consult("refund", "APPLY_UNAVAILABLE_FULL_REFUND")
        ledger.cite(policy_ref)

        captured_total = float(pay_info["captured_total"])
        entities = _empty_entities()
        entities["order_ids"] = [order_id]
        entities["item_ids"] = item_ids
        entities["seller_ids"] = seller_ids
        entities["payment_references"] = captured_refs

        if captured_total > 0:
            parties: list[dict[str, str | None]] = (
                [{"party_type": "seller", "party_id": sid} for sid in seller_ids]
                if seller_ids
                else [{"party_type": "platform", "party_id": None}]
            )
            return _build_output(
                case_id=case_id,
                primary_issue="unavailable_order_paid",
                case_status="action_required",
                confidence=0.95,
                affected_entities=entities,
                cause_code="UNAVAILABLE_ORDER_UNREFUNDED_PAYMENT",
                responsible_parties=parties,
                evidence_refs=ledger.cited_refs,
                data_conflicts=[],
                recommended_refund_brl=captured_total,
                refund_lines=[
                    {
                        "reason_code": "UNAVAILABLE_ORDER_FULL_REFUND",
                        "amount_brl": captured_total,
                        "entity_id": order_id,
                    }
                ],
                resolution_actions=["ISSUE_FULL_REFUND"],
            )

        return _build_output(
            case_id=case_id,
            primary_issue="unsupported_claim",
            case_status="no_action",
            confidence=0.9,
            affected_entities=entities,
            cause_code="NO_CAPTURED_PAYMENT_ON_UNAVAILABLE_ORDER",
            responsible_parties=[{"party_type": "customer", "party_id": customer_id}],
            evidence_refs=ledger.cited_refs,
            data_conflicts=[],
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["DENY_CLAIM_NO_CHARGE_CAPTURED"],
        )

    async def _handle_payment_complaint(
        self,
        *,
        case_id: str,
        order_id: str,
        customer_id: str | None,
        ledger: EvidenceLedger,
        observed: dict[str, set[str]],
        order_agent: OrderAgent,
        payment_agent: PaymentAgent,
        policy_agent: PolicyAgent,
    ) -> dict[str, Any]:
        self._assign(case_id, order_agent.actor, "LOOKUP_ORDER_ITEMS")
        items, items_ref, _ = await order_agent.lookup_items(order_id)
        ledger.cite(items_ref)

        item_ids = [str(item["item_id"]) for item in items]
        seller_ids = sorted({str(item["seller_id"]) for item in items})
        observed["item_ids"].update(item_ids)
        observed["seller_ids"].update(seller_ids)
        items_total = _round_brl(
            sum(float(item["price"]) + float(item["freight_value"]) for item in items)
        )

        self._assign(case_id, payment_agent.actor, "CHECK_PAYMENTS")
        pay_info, pay_ref = await payment_agent.inspect_payments(order_id, items_total=items_total)
        ledger.cite(pay_ref)

        captured = list(pay_info["captured"])
        captured_refs = [str(p["payment_reference"]) for p in captured]
        observed["payment_references"].update(captured_refs)

        entities = _empty_entities()
        entities["order_ids"] = [order_id]
        entities["item_ids"] = item_ids
        entities["seller_ids"] = seller_ids
        entities["payment_references"] = captured_refs

        verdict = str(pay_info["verdict"])
        self._assign(case_id, policy_agent.actor, "CHECK_PAYMENTS_POLICY")
        _, policy_ref = await policy_agent.consult("payments", f"APPLY_{verdict}")
        ledger.cite(policy_ref)

        if verdict == "DUPLICATE_CAPTURE":
            dup = pay_info["duplicate_capture"]
            dup_amount = _round_brl(float(dup["payment_value"]))
            dup_ref = str(dup["payment_reference"])
            return _build_output(
                case_id=case_id,
                primary_issue="duplicate_charge",
                case_status="action_required",
                confidence=0.95,
                affected_entities=entities,
                cause_code="DUPLICATE_PAYMENT_CAPTURE",
                responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                evidence_refs=ledger.cited_refs,
                data_conflicts=[],
                recommended_refund_brl=dup_amount,
                refund_lines=[
                    {
                        "reason_code": "DUPLICATE_CAPTURE_REFUND",
                        "amount_brl": dup_amount,
                        "entity_id": dup_ref,
                    }
                ],
                resolution_actions=[
                    "REFUND_DUPLICATE_CAPTURE",
                    "ESCALATE_TO_PAYMENT_PROVIDER",
                ],
            )

        if verdict == "PAYMENT_OVERCHARGE":
            diff = _round_brl(float(pay_info["captured_total"]) - items_total)
            line_entity = captured_refs[0] if len(captured_refs) == 1 else order_id
            return _build_output(
                case_id=case_id,
                primary_issue="payment_mismatch",
                case_status="action_required",
                confidence=0.95,
                affected_entities=entities,
                cause_code="CAPTURED_AMOUNT_EXCEEDS_ORDER_TOTAL",
                responsible_parties=[{"party_type": "payment_provider", "party_id": None}],
                evidence_refs=ledger.cited_refs,
                data_conflicts=[],
                recommended_refund_brl=diff,
                refund_lines=[
                    {
                        "reason_code": "PAYMENT_OVERCHARGE_REFUND",
                        "amount_brl": diff,
                        "entity_id": line_entity,
                    }
                ],
                resolution_actions=[
                    "REFUND_OVERCHARGE_DIFFERENCE",
                    "ESCALATE_TO_PAYMENT_PROVIDER",
                ],
            )

        if verdict == "VALID_SPLIT_PAYMENT":
            return _build_output(
                case_id=case_id,
                primary_issue="valid_split_payment",
                case_status="no_action",
                confidence=0.95,
                affected_entities=entities,
                cause_code="VALID_SPLIT_PAYMENT_NO_OVERCHARGE",
                responsible_parties=[{"party_type": "customer", "party_id": customer_id}],
                evidence_refs=ledger.cited_refs,
                data_conflicts=[],
                recommended_refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["EXPLAIN_VALID_SPLIT_PAYMENT"],
            )

        return _build_output(
            case_id=case_id,
            primary_issue="unsupported_claim",
            case_status="no_action",
            confidence=0.9,
            affected_entities=entities,
            cause_code="PAYMENT_RECONCILED_WITH_ORDER_TOTAL",
            responsible_parties=[{"party_type": "customer", "party_id": customer_id}],
            evidence_refs=ledger.cited_refs,
            data_conflicts=[],
            recommended_refund_brl=0.0,
            refund_lines=[],
            resolution_actions=["DENY_CLAIM_PAYMENT_RECONCILED"],
        )

    async def _handle_delivery_complaint(
        self,
        *,
        case_id: str,
        order_id: str,
        order_data: dict[str, Any],
        customer_id: str | None,
        ledger: EvidenceLedger,
        observed: dict[str, set[str]],
        order_agent: OrderAgent,
        shipment_agent: ShipmentAgent,
        policy_agent: PolicyAgent,
    ) -> dict[str, Any]:
        self._assign(case_id, shipment_agent.actor, "CHECK_SHIPMENT")
        ship_info, ship_ref = await shipment_agent.inspect_shipment(order_id, order_data)
        ledger.cite(ship_ref)

        if not ship_info["found"]:
            return _build_output(
                case_id=case_id,
                primary_issue="insufficient_evidence",
                case_status="needs_investigation",
                confidence=0.3,
                affected_entities={**_empty_entities(), "order_ids": [order_id]},
                cause_code="SHIPMENT_RECORD_NOT_FOUND",
                responsible_parties=[{"party_type": "unknown", "party_id": None}],
                evidence_refs=ledger.cited_refs,
                data_conflicts=[],
                recommended_refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
            )

        shipment = ship_info["shipment"]
        shipment_id = str(shipment["shipment_id"])
        observed["shipment_ids"].add(shipment_id)

        data_conflicts: list[dict[str, Any]] = []
        if ship_info["has_conflict"]:
            self._assign(case_id, policy_agent.actor, "RESOLVE_DATA_SOURCE_CONFLICT")
            _, ds_policy_ref = await policy_agent.consult(
                "data_sources", "PREFER_SHIPMENT_DELIVERY_DATE"
            )
            ledger.cite(ds_policy_ref)
            data_conflicts.append(
                {
                    "field": "delivered_at",
                    "sources": ["order", "shipment"],
                    "selected_source": "shipment",
                    "resolution_code": "AUTHORITATIVE_SHIPMENT_TRACKING",
                }
            )

        # Authoritative delivery date is carrier tracking (shipment) when present.
        delivered_dt = _parse_timestamp(
            shipment.get("delivered_at") or order_data.get("order_delivered_customer_date")
        )
        estimated_dt = _parse_timestamp(
            shipment.get("estimated_delivery_date")
            or order_data.get("order_estimated_delivery_date")
        )

        if delivered_dt is None or estimated_dt is None:
            return _build_output(
                case_id=case_id,
                primary_issue="insufficient_evidence",
                case_status="needs_investigation",
                confidence=0.3,
                affected_entities={
                    **_empty_entities(),
                    "order_ids": [order_id],
                    "shipment_ids": [shipment_id],
                },
                cause_code="INCOMPLETE_DELIVERY_TIMESTAMPS",
                responsible_parties=[{"party_type": "unknown", "party_id": None}],
                evidence_refs=ledger.cited_refs,
                data_conflicts=data_conflicts,
                recommended_refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["ESCALATE_TO_MANUAL_REVIEW"],
            )

        # Policy: late delivery to customer is determined strictly by calendar day.
        is_late = delivered_dt.date() > estimated_dt.date()
        confidence = 0.85 if data_conflicts else 0.95

        if not is_late:
            self._assign(case_id, policy_agent.actor, "CHECK_LATE_DELIVERY_POLICY")
            _, policy_ref = await policy_agent.consult(
                "late_delivery", "DELIVERY_ON_TIME_UNSUPPORTED_CLAIM"
            )
            ledger.cite(policy_ref)
            entities = _empty_entities()
            entities["order_ids"] = [order_id]
            entities["shipment_ids"] = [shipment_id]
            return _build_output(
                case_id=case_id,
                primary_issue="unsupported_claim",
                case_status="no_action",
                confidence=confidence,
                affected_entities=entities,
                cause_code="CLAIM_CONTRADICTED_BY_DELIVERY_EVIDENCE",
                responsible_parties=[{"party_type": "customer", "party_id": customer_id}],
                evidence_refs=ledger.cited_refs,
                data_conflicts=data_conflicts,
                recommended_refund_brl=0.0,
                refund_lines=[],
                resolution_actions=["DENY_CLAIM_WITH_DELIVERY_PROOF"],
            )

        # Order arrived late: inspect items for shipping_limit_date (full timestamp) and freight.
        self._assign(case_id, order_agent.actor, "LOOKUP_ORDER_ITEMS")
        items, items_ref, _ = await order_agent.lookup_items(order_id)
        ledger.cite(items_ref)

        item_ids = [str(item["item_id"]) for item in items]
        seller_ids = sorted({str(item["seller_id"]) for item in items})
        observed["item_ids"].update(item_ids)
        observed["seller_ids"].update(seller_ids)

        self._assign(case_id, policy_agent.actor, "CHECK_LATE_DELIVERY_POLICY")
        _, policy_ref = await policy_agent.consult("late_delivery", "APPLY_LATE_DELIVERY_POLICY")
        ledger.cite(policy_ref)

        handed_dt = _parse_timestamp(shipment.get("handed_to_carrier_at"))
        item_limits = [
            (str(item["seller_id"]), _parse_timestamp(item.get("shipping_limit_date")))
            for item in items
        ]
        valid_limits = [lim for _, lim in item_limits if lim is not None]
        latest_limit = max(valid_limits) if valid_limits else None

        freight_total = _round_brl(sum(float(item["freight_value"]) for item in items))
        entities = _empty_entities()
        entities["order_ids"] = [order_id]
        entities["item_ids"] = item_ids
        entities["seller_ids"] = seller_ids
        entities["shipment_ids"] = [shipment_id]

        # Seller handoff lateness compares full timestamps (date AND time).
        seller_was_late = bool(
            handed_dt is not None and latest_limit is not None and handed_dt > latest_limit
        )
        if seller_was_late:
            late_sellers = sorted(
                {
                    sid
                    for sid, lim in item_limits
                    if lim is not None and handed_dt is not None and handed_dt > lim
                }
            )
            return _build_output(
                case_id=case_id,
                primary_issue="late_delivery_seller",
                case_status="action_required",
                confidence=confidence,
                affected_entities=entities,
                cause_code="SELLER_LATE_HANDOFF_TO_CARRIER",
                responsible_parties=[
                    {"party_type": "seller", "party_id": sid} for sid in late_sellers
                ],
                evidence_refs=ledger.cited_refs,
                data_conflicts=data_conflicts,
                recommended_refund_brl=freight_total,
                refund_lines=[
                    {
                        "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                        "amount_brl": freight_total,
                        "entity_id": order_id,
                    }
                ],
                resolution_actions=["ISSUE_FREIGHT_REFUND", "RECORD_SELLER_SLA_BREACH"],
            )

        carrier_id = shipment.get("carrier_id")
        return _build_output(
            case_id=case_id,
            primary_issue="late_delivery_logistics",
            case_status="action_required",
            confidence=confidence,
            affected_entities=entities,
            cause_code="CARRIER_TRANSIT_DELAY",
            responsible_parties=[
                {"party_type": "logistics_provider", "party_id": carrier_id}
            ],
            evidence_refs=ledger.cited_refs,
            data_conflicts=data_conflicts,
            recommended_refund_brl=freight_total,
            refund_lines=[
                {
                    "reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                    "amount_brl": freight_total,
                    "entity_id": order_id,
                }
            ],
            resolution_actions=["ISSUE_FREIGHT_REFUND", "ESCALATE_TO_CARRIER"],
        )

    async def _handle_general_active(
        self,
        *,
        case_id: str,
        order_id: str,
        order_data: dict[str, Any],
        customer_id: str | None,
        ledger: EvidenceLedger,
        observed: dict[str, set[str]],
        order_agent: OrderAgent,
        payment_agent: PaymentAgent,
        shipment_agent: ShipmentAgent,
        policy_agent: PolicyAgent,
    ) -> dict[str, Any]:
        # Ambiguous complaint: inspect payments first; if clean, fall back to delivery.
        draft = await self._handle_payment_complaint(
            case_id=case_id,
            order_id=order_id,
            customer_id=customer_id,
            ledger=ledger,
            observed=observed,
            order_agent=order_agent,
            payment_agent=payment_agent,
            policy_agent=policy_agent,
        )
        if draft["assessment"]["primary_issue"] != "unsupported_claim":
            return draft
        return await self._handle_delivery_complaint(
            case_id=case_id,
            order_id=order_id,
            order_data=order_data,
            customer_id=customer_id,
            ledger=ledger,
            observed=observed,
            order_agent=order_agent,
            shipment_agent=shipment_agent,
            policy_agent=policy_agent,
        )


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Run the L3A coordinator + specialist agents + verifier workflow for one case."""
    coordinator = Coordinator(gateway, trace)
    return await coordinator.solve(case)
