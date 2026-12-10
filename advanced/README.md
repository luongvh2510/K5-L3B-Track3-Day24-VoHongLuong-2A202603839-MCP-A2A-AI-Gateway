# Bài tập nâng cao (Bonus) · Day 24 · Track 3

Thư mục này chứa cả hai bài Bonus (+5đ MCP Apps và +5đ AG-UI), không chỉnh sửa `src/student_agent/workflow.py` hay các tệp hạ tầng bị khóa.

## Cài đặt phụ thuộc

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev,advanced]"
```

## Chạy toàn bộ test Bonus

```powershell
.\.venv\Scripts\pytest.exe -q advanced
.\.venv\Scripts\ruff.exe check .
```

Kết quả kỳ vọng: `7 passed` (4 test in-process `mcp.Client` cho MCP Apps + 3 test thứ tự sự kiện SSE / JSON Patch / follow-up chat / `RUN_ERROR` cho AG-UI).

---

## Bài 1 · MCP Apps (`advanced/mcp_apps/`)

Server `case-review` dùng `mcp.server.apps.Apps`, chỉ **đọc** `outputs/` và `traces/trace.jsonl`, không gọi Evidence Gateway và không sửa `outputs/`.

- **Tệp chính**:
  - `advanced/mcp_apps/server.py`: MCP server `case-review` với các tool:
    - `review_case(case_id)` gắn `_meta.ui.resourceUri = "ui://case-review/review.html"`, trả đủ cả `content` text và `structuredContent` (kết luận, refund, xung đột, timeline trace, ánh xạ `evidence_ref` ↔ `tool_result_consumed`, phát hiện ref `"không liên kết"`).
    - `flag_case(case_id, reason_code)` với `_meta.ui.visibility = ["app"]`, kiểm tra `CASE_ID_PATTERN` (chặn path traversal) và `^[A-Z][A-Z0-9_]{2,79}$`, idempotent khi ghi vào `review/flags.jsonl`.
    - `list_cases()` và `list_flagged()` cho model.
  - `advanced/mcp_apps/review.html`: giao diện HTML tự chứa (`text/html;profile=mcp-app`), không tải CDN, chỉ dùng `textContent`, kiểm tra `event.source === window.parent`, tuân thủ giao thức `postMessage` JSON-RPC 2026-01-26 (`ui/initialize` → `ui/notifications/initialized` → `tool-input` / `tool-result` → `tools/call` → `size-changed`).
  - `advanced/mcp_apps/demo_host.py` + `host.html`: host cục bộ hiển thị `ui://case-review/review.html` trong iframe sandbox và nối `postMessage` tới server qua `mcp.Client`.
  - `advanced/mcp_apps/test_case_review.py`: 4 bài test client in-process.

- **Cách chạy**:
  ```powershell
  # Chạy MCP Apps server trực tiếp (Streamable HTTP):
  .\.venv\Scripts\python.exe -m advanced.mcp_apps.server --port 8011

  # Hoặc chạy kèm demo host để mở trên trình duyệt (http://127.0.0.1:8012):
  .\.venv\Scripts\python.exe -m advanced.mcp_apps.demo_host --port 8012
  ```

---

## Bài 2 · AG-UI (`advanced/ag_ui/`)

Web app hai khung (**Timeline điều tra** theo thời gian thực qua SSE + **Chat hỏi đáp** theo `threadId`), bọc nguyên `solve_case` bằng `ObservingGateway` và `ObservingTrace`.

- **Tệp chính**:
  - `advanced/ag_ui/app.py`:
    - `ObservingGateway`: bọc `ResilientGateway`, phát đủ `TOOL_CALL_START` → `TOOL_CALL_ARGS` → `TOOL_CALL_END` → `TOOL_CALL_RESULT` (chỉ mang tóm tắt `{evidence_ref, domain, found, retries}`, không đẩy dữ liệu khách hàng thô).
    - `ObservingTrace`: ghi trace demo riêng vào `traces/agui-trace.jsonl` (không trộn vào `traces/trace.jsonl`), phát cặp `STEP_STARTED` / `STEP_FINISHED` khớp `stepName` và `STATE_DELTA` (`add /timeline/-`).
    - `AgUiService` & endpoint `POST /api/agent`: nhận `RunAgentInput`, mã hóa SSE bằng `EventEncoder`, lưu ngữ cảnh theo `threadId` để trả lời câu hỏi tiếp theo chỉ từ `output` đã có (qua `LLMGateway` kèm rule fallback), và chuyển mọi lỗi của solver thành `RUN_ERROR` kết thúc stream gọn gàng.
  - `advanced/ag_ui/index.html`: frontend HTML/JS thuần tự đọc SSE qua `fetch` (`ReadableStream`) và áp dụng RFC 6902 JSON Patch lên state.
  - `advanced/ag_ui/test_ag_ui.py`: 3 bài test kiểm tra thứ tự toàn bộ event AG-UI, tái tạo state từ `STATE_SNAPSHOT` + `STATE_DELTA`, hiển thị retry, follow-up chat cùng `threadId` và `RUN_ERROR`.

- **Cách chạy demo (với `--fault-rate 0.05`)**:
  ```powershell
  # Terminal 1: bật MCP Evidence Gateway có tiêm lỗi 5%
  .\.venv\Scripts\day24.exe mock-server --fault-rate 0.05

  # Terminal 2: bật AG-UI Web App rồi mở http://127.0.0.1:8013
  .\.venv\Scripts\python.exe -m advanced.ag_ui.app --port 8013
  ```
