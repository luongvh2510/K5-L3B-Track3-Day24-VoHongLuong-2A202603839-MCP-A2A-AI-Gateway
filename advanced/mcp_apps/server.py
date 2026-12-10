"""MCP Apps server `case-review`: human-in-the-loop review over outputs/ and traces/.

Constraints (docs/advanced/01-mcp-apps.md):
- Read-only over outputs/ and traces/; never calls Evidence Gateway, never modifies outputs/.
- Validates case_id with CASE_ID_PATTERN to block path traversal.
- Validates reason_code with ^[A-Z][A-Z0-9_]{2,79}$.
- flag_case has _meta.ui.visibility = ["app"] and is idempotent on (case_id, reason_code).
- review_case binds ui://case-review/review.html (text/html;profile=mcp-app) and still returns
  meaningful text content for non-Apps hosts.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from student_agent.cases import CASE_ID_PATTERN

REVIEW_URI = "ui://case-review/review.html"
REASON_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
HTML_PATH = Path(__file__).resolve().with_name("review.html")


def _validate_case_id(case_id: str) -> str:
    if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
        raise ToolError(f"invalid case_id {case_id!r}: must match {CASE_ID_PATTERN.pattern}")
    return case_id


def _validate_reason_code(reason_code: str) -> str:
    if not isinstance(reason_code, str) or not REASON_CODE_PATTERN.fullmatch(reason_code):
        raise ToolError(
            f"invalid reason_code {reason_code!r}: must match {REASON_CODE_PATTERN.pattern}"
        )
    return reason_code


class CaseReviewStore:
    """Read-only view over outputs/ and traces/, plus append-only idempotent review/flags.jsonl."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.outputs_dir = self.root / "outputs"
        self.trace_path = self.root / "traces" / "trace.jsonl"
        self.flags_path = self.root / "review" / "flags.jsonl"

    def _output_file(self, case_id: str) -> Path:
        valid_id = _validate_case_id(case_id)
        candidate = (self.outputs_dir / f"{valid_id}.json").resolve()
        if candidate.parent != self.outputs_dir.resolve():
            raise ToolError(f"path traversal rejected for case_id {case_id!r}")
        if not candidate.is_file():
            raise ToolError(f"case output not found: {valid_id}")
        return candidate

    def load_output(self, case_id: str) -> dict[str, Any]:
        path = self._output_file(case_id)
        return json.loads(path.read_text(encoding="utf-8"))

    def load_trace_events(self, case_id: str) -> list[dict[str, Any]]:
        valid_id = _validate_case_id(case_id)
        if not self.trace_path.is_file():
            return []
        events: list[dict[str, Any]] = []
        for line in self.trace_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            if item.get("case_id") == valid_id:
                events.append(item)
        return events

    def load_flags(self, case_id: str | None = None) -> list[dict[str, Any]]:
        if not self.flags_path.is_file():
            return []
        records: list[dict[str, Any]] = []
        for line in self.flags_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            if case_id is None or item.get("case_id") == case_id:
                records.append(item)
        return records

    def flag_case(self, case_id: str, reason_code: str) -> dict[str, Any]:
        valid_id = _validate_case_id(case_id)
        valid_reason = _validate_reason_code(reason_code)
        self._output_file(valid_id)  # ensure the case exists without modifying outputs/

        existing = self.load_flags(valid_id)
        for record in existing:
            if record.get("reason_code") == valid_reason:
                return {**record, "created": False}

        self.flags_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "case_id": valid_id,
            "reason_code": valid_reason,
            "flagged_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        with self.flags_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        return {**record, "created": True}

    def list_cases(self) -> list[dict[str, Any]]:
        if not self.outputs_dir.is_dir():
            return []
        flagged_ids = {f["case_id"] for f in self.load_flags()}
        rows: list[dict[str, Any]] = []
        for path in sorted(self.outputs_dir.glob("*.json")):
            if not CASE_ID_PATTERN.fullmatch(path.stem):
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            assessment = data.get("assessment", {})
            fin = data.get("financial_resolution", {})
            rows.append(
                {
                    "case_id": data.get("case_id", path.stem),
                    "primary_issue": assessment.get("primary_issue"),
                    "case_status": assessment.get("case_status"),
                    "confidence": assessment.get("confidence"),
                    "recommended_refund_brl": fin.get("recommended_refund_brl", 0.0),
                    "has_conflicts": bool(data.get("data_conflicts")),
                    "flagged": path.stem in flagged_ids,
                }
            )
        return rows

    def build_review_payload(self, case_id: str) -> dict[str, Any]:
        output = self.load_output(case_id)
        events = self.load_trace_events(case_id)

        consumed_by: dict[str, list[str]] = {}
        timeline: list[dict[str, Any]] = []
        for ev in events:
            timeline.append(
                {
                    "event_id": ev.get("event_id"),
                    "occurred_at": ev.get("occurred_at"),
                    "actor": ev.get("actor"),
                    "target": ev.get("target"),
                    "event_type": ev.get("event_type"),
                    "decision_code": ev.get("decision_code"),
                    "tool_name": ev.get("tool_name"),
                    "evidence_refs": ev.get("evidence_refs", []),
                }
            )
            if ev.get("event_type") == "tool_result_consumed":
                actor = str(ev.get("actor") or "unknown")
                for ref in ev.get("evidence_refs", []):
                    actors = consumed_by.setdefault(str(ref), [])
                    if actor not in actors:
                        actors.append(actor)

        evidence_entries: list[dict[str, Any]] = []
        unlinked: list[str] = []
        for ref in output.get("evidence_refs", []):
            actors = consumed_by.get(str(ref), [])
            linked = bool(actors)
            if not linked:
                unlinked.append(str(ref))
            evidence_entries.append(
                {
                    "evidence_ref": str(ref),
                    "consumed_by": actors,
                    "linked": linked,
                    "status": "linked" if linked else "không liên kết",
                }
            )

        return {
            "case_id": output["case_id"],
            "assessment": output["assessment"],
            "financial_resolution": output["financial_resolution"],
            "responsible_parties": output.get("root_cause_analysis", {}).get(
                "responsible_parties", []
            ),
            "data_conflicts": output.get("data_conflicts", []),
            "affected_entities": output.get("affected_entities", {}),
            "resolution_actions": output.get("resolution_actions", []),
            "timeline": timeline,
            "evidence_refs": evidence_entries,
            "unlinked_evidence_refs": unlinked,
            "flags": self.load_flags(case_id),
        }


def build_case_review_server(root: Path | None = None) -> MCPServer:
    """Construct the `case-review` MCP server with the MCP Apps extension."""
    store = CaseReviewStore(root or Path.cwd())
    apps = Apps()
    apps.add_html_resource(
        REVIEW_URI,
        HTML_PATH.read_text(encoding="utf-8"),
        name="case-review-ui",
        title="Case Review Dashboard",
        description="Operator review view for investigated complaint cases.",
        prefers_border=True,
    )

    @apps.tool(
        resource_uri=REVIEW_URI,
        description="Review an investigated case: assessment, refund, trace, and evidence.",
    )
    def review_case(case_id: str) -> CallToolResult:
        payload = store.build_review_payload(case_id)
        assessment = payload["assessment"]
        fin = payload["financial_resolution"]
        unlinked = payload["unlinked_evidence_refs"]
        summary = (
            f"Case {payload['case_id']}: issue={assessment['primary_issue']} "
            f"status={assessment['case_status']} confidence={assessment['confidence']} "
            f"refund={fin['recommended_refund_brl']} {fin['currency']} "
            f"conflicts={len(payload['data_conflicts'])} "
            f"evidence={len(payload['evidence_refs'])} (unlinked={len(unlinked)}) "
            f"trace_events={len(payload['timeline'])}"
        )
        return CallToolResult(
            content=[TextContent(type="text", text=summary)],
            structured_content=payload,
        )

    @apps.tool(
        resource_uri=REVIEW_URI,
        visibility=["app"],
        description=(
            "Flag a case for human follow-up (app-only, idempotent, writes review/flags.jsonl)."
        ),
    )
    def flag_case(case_id: str, reason_code: str) -> CallToolResult:
        result = store.flag_case(case_id, reason_code)
        verb = "Flagged" if result["created"] else "Already flagged"
        text = f"{verb} {result['case_id']} with reason_code={result['reason_code']}"
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=result,
        )

    server = MCPServer(
        "case-review",
        instructions=(
            "Read-only review server over outputs/ and traces/. "
            "Use list_cases, review_case, and list_flagged to inspect agent outputs."
        ),
        extensions=[apps],
    )

    @server.tool(description="List investigated cases from outputs/ with status and flag state.")
    def list_cases() -> dict[str, Any]:
        cases = store.list_cases()
        return {"count": len(cases), "cases": cases}

    @server.tool(description="List all cases flagged by operators in review/flags.jsonl.")
    def list_flagged() -> dict[str, Any]:
        flags = store.load_flags()
        return {"count": len(flags), "flags": flags}

    return server


def main() -> None:
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="Run the case-review MCP Apps server")
    parser.add_argument(
        "--root", default=".", help="repository root containing outputs/ and traces/"
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8011)
    args = parser.parse_args()

    server = build_case_review_server(Path(args.root))
    app = server.streamable_http_app(stateless_http=True, json_response=True)
    print(f"MCP Apps server case-review listening at http://{args.host}:{args.port}/mcp")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
