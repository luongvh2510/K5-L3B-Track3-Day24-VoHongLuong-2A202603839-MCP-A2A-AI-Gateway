"""AG-UI SSE backend wrapping `solve_case` without modifying `src/student_agent/workflow.py`.

Observability wrappers:
- ObservingGateway: emits TOOL_CALL_START -> TOOL_CALL_ARGS -> TOOL_CALL_END -> TOOL_CALL_RESULT
  (summary only: evidence_ref, domain, found, retries — never full raw data or secrets).
- ObservingTrace: writes events to a dedicated trace file (`traces/agui-trace.jsonl`) and pushes
  STEP_STARTED / STEP_FINISHED plus STATE_DELTA (`add /timeline/-`) into the SSE queue.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

from ag_ui.core import (
    BaseEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from ag_ui.encoder import EventEncoder
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from student_agent.cases import CASE_ID_PATTERN, load_case_set
from student_agent.config import Settings
from student_agent.contracts import Contracts
from student_agent.llm_gateway import LLMGateway, build_llm_gateway_from_env
from student_agent.mcp_gateway import connect_gateway
from student_agent.resilience import GatewayError, ResilientGateway, ToolOutcome
from student_agent.trace import TraceWriter
from student_agent.workflow import solve_case

INDEX_HTML_PATH = Path(__file__).resolve().with_name("index.html")
SolverFn = Callable[[dict[str, Any], Any, Any], Awaitable[dict[str, Any]]]


class ObservingGateway:
    """Wraps ResilientGateway to stream AG-UI TOOL_CALL_* events without altering solve_case."""

    def __init__(self, inner: ResilientGateway, queue: asyncio.Queue[BaseEvent | None]) -> None:
        self._inner = inner
        self._queue = queue

    @property
    def stats(self) -> Any:
        return self._inner.stats

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    def forget_case(self, case_id: str) -> None:
        self._inner.forget_case(case_id)

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        tool_call_id = f"tc_{secrets.token_hex(6)}"
        safe_args = {"case_id": case_id, **arguments}
        retries_before = int(getattr(self._inner.stats, "retries", 0))

        self._queue.put_nowait(
            ToolCallStartEvent(tool_call_id=tool_call_id, tool_call_name=tool_name)
        )
        self._queue.put_nowait(
            ToolCallArgsEvent(
                tool_call_id=tool_call_id,
                delta=json.dumps(safe_args, ensure_ascii=False, sort_keys=True),
            )
        )
        try:
            evidence = await self._inner.call(tool_name, case_id=case_id, **arguments)
        except GatewayError as exc:
            retries_used = int(getattr(self._inner.stats, "retries", 0)) - retries_before
            self._queue.put_nowait(ToolCallEndEvent(tool_call_id=tool_call_id))
            err_summary = {
                "ok": False,
                "error_kind": str(exc.kind),
                "retries": retries_used,
            }
            self._queue.put_nowait(
                ToolCallResultEvent(
                    message_id=f"msg_{tool_call_id}",
                    tool_call_id=tool_call_id,
                    content=json.dumps(err_summary, ensure_ascii=False),
                    role="tool",
                )
            )
            self._queue.put_nowait(
                StateDeltaEvent(
                    delta=[
                        {
                            "op": "add",
                            "path": "/toolCalls/-",
                            "value": {"tool": tool_name, **err_summary},
                        }
                    ]
                )
            )
            raise

        retries_used = int(getattr(self._inner.stats, "retries", 0)) - retries_before
        data = evidence.get("data")
        found = bool(data.get("found", True)) if isinstance(data, dict) else True
        # Never stream raw customer data — summary only.
        summary = {
            "evidence_ref": evidence["evidence_ref"],
            "domain": evidence["domain"],
            "found": found,
            "retries": retries_used,
        }
        self._queue.put_nowait(ToolCallEndEvent(tool_call_id=tool_call_id))
        self._queue.put_nowait(
            ToolCallResultEvent(
                message_id=f"msg_{tool_call_id}",
                tool_call_id=tool_call_id,
                content=json.dumps(summary, ensure_ascii=False),
                role="tool",
            )
        )
        self._queue.put_nowait(
            StateDeltaEvent(
                delta=[
                    {
                        "op": "add",
                        "path": "/toolCalls/-",
                        "value": {"tool": tool_name, **summary},
                    }
                ]
            )
        )
        return evidence

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> ToolOutcome:
        try:
            evidence = await self.call(tool_name, case_id=case_id, **arguments)
        except GatewayError as exc:
            return ToolOutcome(False, None, exc.kind, str(exc), exc.idempotency_key)
        return ToolOutcome(True, evidence, None, None, "")


class ObservingTrace:
    """Wraps TraceWriter to emit STEP_STARTED/STEP_FINISHED and STATE_DELTA for every event."""

    def __init__(self, inner: TraceWriter, queue: asyncio.Queue[BaseEvent | None]) -> None:
        self._inner = inner
        self._queue = queue
        self._open_steps: dict[str, list[str]] = {}

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._inner.emit(**kwargs)
        event_type = event["event_type"]
        actor = event["actor"]
        target = event.get("target")
        code = event.get("decision_code")

        if event_type == "task_assigned" and target:
            step_name = f"{target}:{code or 'TASK'}"
            self._open_steps.setdefault(str(target), []).append(step_name)
            self._queue.put_nowait(StepStartedEvent(step_name=step_name))
        elif event_type == "handoff":
            stack = self._open_steps.get(str(actor))
            if stack:
                step_name = stack.pop()
                self._queue.put_nowait(StepFinishedEvent(step_name=step_name))
        elif event_type == "verification_completed":
            self._queue.put_nowait(StepStartedEvent(step_name="verifier:verify"))
            self._queue.put_nowait(StepFinishedEvent(step_name="verifier:verify"))

        safe_item = {
            "event_id": event["event_id"],
            "occurred_at": event["occurred_at"],
            "event_type": event_type,
            "actor": actor,
            "target": target,
            "tool_name": event.get("tool_name"),
            "decision_code": code,
            "evidence_refs": event.get("evidence_refs", []),
        }
        self._queue.put_nowait(
            StateDeltaEvent(delta=[{"op": "add", "path": "/timeline/-", "value": safe_item}])
        )
        return event

    def close_remaining_steps(self) -> None:
        for stack in self._open_steps.values():
            while stack:
                self._queue.put_nowait(StepFinishedEvent(step_name=stack.pop()))


def format_output_summary(output: dict[str, Any]) -> str:
    assessment = output["assessment"]
    fin = output["financial_resolution"]
    parties = output.get("root_cause_analysis", {}).get("responsible_parties", [])
    party_str = ", ".join(
        f"{p['party_type']}" + (f" ({p['party_id']})" if p.get("party_id") else "")
        for p in parties
    ) or "unknown"
    conflicts = output.get("data_conflicts", [])
    conflict_note = (
        f" Đã xử lý {len(conflicts)} xung đột nguồn dữ liệu "
        f"(chọn {conflicts[0]['selected_source']})."
        if conflicts
        else ""
    )
    return (
        f"Hoàn tất điều tra {output['case_id']}: kết luận `{assessment['primary_issue']}` "
        f"(trạng thái `{assessment['case_status']}`, confidence {assessment['confidence']:.2f}). "
        f"Đề xuất hoàn {fin['recommended_refund_brl']:.2f} {fin['currency']}; "
        f"bên chịu trách nhiệm: {party_str}; trích dẫn {len(output['evidence_refs'])} bằng chứng."
        f"{conflict_note}"
    )


def answer_question_from_output(output: dict[str, Any], question: str) -> str:
    """Deterministic Q&A answering strictly from the investigated case output."""
    q = (question or "").lower()
    assessment = output["assessment"]
    fin = output["financial_resolution"]
    parties = output.get("root_cause_analysis", {}).get("responsible_parties", [])
    refs = output.get("evidence_refs", [])
    conflicts = output.get("data_conflicts", [])
    actions = output.get("resolution_actions", [])

    if any(k in q for k in ("hoàn", "tiền", "refund", "bao nhiêu", "amount", "brl")):
        lines = fin.get("refund_lines", [])
        detail = (
            "; ".join(
                f"{line['reason_code']}: {line['amount_brl']:.2f} BRL (entity {line['entity_id']})"
                for line in lines
            )
            if lines
            else "không có dòng hoàn tiền"
        )
        return (
            f"Với case {output['case_id']}, số tiền hoàn đề xuất là "
            f"{fin['recommended_refund_brl']:.2f} {fin['currency']} ({detail})."
        )

    if any(k in q for k in ("ai", "chịu trách nhiệm", "responsible", "bên", "lỗi")):
        party_str = ", ".join(
            f"{p['party_type']}" + (f" ({p['party_id']})" if p.get("party_id") else "")
            for p in parties
        ) or "unknown"
        causes = ", ".join(
            c["cause_code"] for c in output.get("root_cause_analysis", {}).get("ranked_causes", [])
        )
        return (
            f"Bên chịu trách nhiệm của {output['case_id']}: {party_str}. "
            f"Nguyên nhân chính: {causes or assessment['primary_issue']}."
        )

    if any(k in q for k in ("bằng chứng", "evidence", "ref", "chứng cứ")):
        return (
            f"Case {output['case_id']} trích dẫn {len(refs)} evidence_ref: "
            + (", ".join(refs) if refs else "không có")
            + "."
        )

    if any(k in q for k in ("xung đột", "conflict", "lệch")):
        if not conflicts:
            return (
                f"Case {output['case_id']} không có xung đột nguồn dữ liệu "
                "(data_conflicts = [])."
            )
        parts = [
            f"trường `{c['field']}` giữa {c['sources']}, chọn `{c['selected_source']}` "
            f"({c['resolution_code']})"
            for c in conflicts
        ]
        return f"Case {output['case_id']} có {len(conflicts)} xung đột: " + "; ".join(parts) + "."

    if any(k in q for k in ("hành động", "action", "xử lý")):
        return (
            f"Hành động khuyến nghị cho {output['case_id']}: "
            + (", ".join(actions) if actions else "không có")
            + f" (trạng thái `{assessment['case_status']}`)."
        )

    return format_output_summary(output)


async def answer_with_llm_fallback(
    output: dict[str, Any], question: str, llm: LLMGateway
) -> str:
    """Answer follow-up chat strictly from `output` via LLMGateway with mandatory rule fallback."""
    rule_answer = answer_question_from_output(output, question)
    if not llm.providers:
        return rule_answer
    result = await llm.complete(
        system=(
            "Answer the operator's follow-up question concisely in Vietnamese using ONLY the "
            "provided case output JSON. Do not invent facts."
        ),
        prompt=json.dumps({"question": question, "output": output}, ensure_ascii=False),
        fallback=lambda: rule_answer,
    )
    return str(result.parsed)


class AgUiService:
    """Orchestrates AG-UI investigation streams and thread-scoped follow-up chat."""

    def __init__(
        self,
        root: Path,
        *,
        solver: SolverFn = solve_case,
        gateway_factory: Callable[[], Any] | None = None,
        case_loader: Callable[[str], dict[str, Any]] | None = None,
        llm_gateway: LLMGateway | None = None,
    ) -> None:
        self.root = root.resolve()
        self.solver = solver
        self._gateway_factory = gateway_factory
        self._case_loader = case_loader
        self.contracts = Contracts(self.root / "contracts" / "schemas")
        self.trace_path = self.root / "traces" / "agui-trace.jsonl"
        self.llm = llm_gateway or build_llm_gateway_from_env()
        self.threads: dict[str, dict[str, Any]] = {}
        self._cases_cache: dict[str, dict[str, Any]] | None = None

    def list_case_ids(self) -> list[str]:
        if self._cases_cache is None:
            self._cases_cache = load_case_set(self.root).cases
        return sorted(self._cases_cache)

    def _load_case(self, case_id: str) -> dict[str, Any]:
        if not CASE_ID_PATTERN.fullmatch(case_id):
            raise ValueError(f"invalid case_id: {case_id!r}")
        if self._case_loader is not None:
            return self._case_loader(case_id)
        if self._cases_cache is None:
            self._cases_cache = load_case_set(self.root).cases
        if case_id not in self._cases_cache:
            raise ValueError(f"unknown case_id: {case_id!r}")
        return self._cases_cache[case_id]

    @contextlib.asynccontextmanager
    async def _open_gateway(self) -> AsyncIterator[ResilientGateway]:
        if self._gateway_factory is not None:
            ctx = self._gateway_factory()
            if hasattr(ctx, "__aenter__"):
                async with ctx as gw:
                    yield gw
            else:
                yield ctx
            return
        settings = Settings.load(self.root)
        async with connect_gateway(
            settings.mcp_endpoint, settings.team_api_key, self.contracts
        ) as raw:
            yield ResilientGateway(raw)

    async def stream_events(self, payload: RunAgentInput) -> AsyncIterator[BaseEvent]:
        thread_id = payload.thread_id
        run_id = payload.run_id
        props = payload.forwarded_props if isinstance(payload.forwarded_props, dict) else {}
        requested_case = props.get("case_id")
        mode = props.get("mode")

        last_user_msg = ""
        for msg in reversed(payload.messages or []):
            if getattr(msg, "role", None) == "user":
                content = getattr(msg, "content", "")
                last_user_msg = content if isinstance(content, str) else str(content)
                break

        is_chat = (
            mode == "chat"
            or (not requested_case and thread_id in self.threads and bool(last_user_msg))
        )

        yield RunStartedEvent(thread_id=thread_id, run_id=run_id)

        if is_chat:
            state = self.threads.get(thread_id)
            if not state or not state.get("output"):
                yield RunErrorEvent(
                    message="Chưa có kết quả điều tra nào trong thread này để hỏi đáp."
                )
                return
            try:
                answer = await answer_with_llm_fallback(state["output"], last_user_msg, self.llm)
            except Exception as exc:
                yield RunErrorEvent(message=f"{type(exc).__name__}: {exc}")
                return
            msg_id = f"msg_{secrets.token_hex(6)}"
            yield TextMessageStartEvent(message_id=msg_id, role="assistant")
            yield TextMessageContentEvent(message_id=msg_id, delta=answer)
            yield TextMessageEndEvent(message_id=msg_id)
            yield RunFinishedEvent(thread_id=thread_id, run_id=run_id)
            return

        # Investigation mode
        case_id = str(requested_case or "").strip()
        if not case_id and last_user_msg:
            case_id = last_user_msg.strip().split()[0]

        try:
            case = self._load_case(case_id)
        except Exception as exc:
            yield RunErrorEvent(message=f"{type(exc).__name__}: {exc}")
            return

        yield StateSnapshotEvent(
            snapshot={
                "status": "running",
                "caseId": case_id,
                "output": None,
                "timeline": [],
                "toolCalls": [],
            }
        )

        queue: asyncio.Queue[BaseEvent | None] = asyncio.Queue()
        self.trace_path.parent.mkdir(parents=True, exist_ok=True)
        writer = TraceWriter(self.trace_path, self.contracts)
        obs_trace = ObservingTrace(writer, queue)
        result_box: dict[str, Any] = {}
        error_box: dict[str, BaseException] = {}

        async def worker() -> None:
            try:
                async with self._open_gateway() as gateway:
                    obs_gw = ObservingGateway(gateway, queue)
                    obs_trace.emit(case_id=case_id, event_type="case_received", actor="coordinator")
                    output = await self.solver(case, obs_gw, obs_trace)
                    self.contracts.validate_output(output, f"agui/{case_id}")
                    obs_trace.close_remaining_steps()
                    obs_trace.emit(
                        case_id=case_id, event_type="case_finalized", actor="coordinator"
                    )
                    gateway.forget_case(case_id)
                    result_box["output"] = output
            except BaseException as exc:  # surface solver/gateway errors cleanly as RUN_ERROR
                obs_trace.close_remaining_steps()
                error_box["error"] = exc
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(worker())
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
            await task
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        if "error" in error_box:
            exc = error_box["error"]
            yield RunErrorEvent(message=f"{type(exc).__name__}: {exc}")
            return

        output = result_box["output"]
        self.threads[thread_id] = {"case_id": case_id, "output": output}

        yield StateDeltaEvent(
            delta=[
                {"op": "replace", "path": "/output", "value": output},
                {"op": "replace", "path": "/status", "value": "done"},
            ]
        )

        msg_id = f"msg_{secrets.token_hex(6)}"
        yield TextMessageStartEvent(message_id=msg_id, role="assistant")
        yield TextMessageContentEvent(message_id=msg_id, delta=format_output_summary(output))
        yield TextMessageEndEvent(message_id=msg_id)
        yield RunFinishedEvent(thread_id=thread_id, run_id=run_id)


def build_agui_app(service: AgUiService) -> Starlette:
    encoder = EventEncoder()
    index_html = INDEX_HTML_PATH.read_text(encoding="utf-8")

    async def index(_: Request) -> HTMLResponse:
        return HTMLResponse(index_html)

    async def list_cases(_: Request) -> JSONResponse:
        return JSONResponse({"case_ids": service.list_case_ids()})

    async def run_agent(request: Request) -> StreamingResponse:
        body = await request.json()
        run_input = RunAgentInput.model_validate(body)

        async def sse_gen() -> AsyncIterator[str]:
            async for event in service.stream_events(run_input):
                yield encoder.encode(event)

        return StreamingResponse(
            sse_gen(),
            media_type=encoder.get_content_type(),
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return Starlette(
        routes=[
            Route("/", index),
            Route("/api/cases", list_cases),
            Route("/api/agent", run_agent, methods=["POST"]),
        ]
    )


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="Run AG-UI investigation timeline & chat app")
    parser.add_argument("--root", default=".")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8013)
    args = parser.parse_args()

    service = AgUiService(Path(args.root))
    print(f"AG-UI Web App listening at http://{args.host}:{args.port}")
    uvicorn.run(build_agui_app(service), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
